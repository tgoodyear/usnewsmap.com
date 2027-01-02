//! Response computations in flight (06 §6.5).
//!
//! A response the in-process cache doesn't hold is computed by a task of
//! its own, not by the request that asked for it, so a slow search keeps
//! going after its visitor stops waiting (the visitor gets `202 Accepted`
//! and asks again). Identical requests share one computation: the first
//! registers it here under its cache key, and the others wait on the same
//! result. When the computation ends, its task stores a successful body in
//! the in-process cache and only then removes the entry, so a request finds
//! either the computation or its result, never neither. Errors, timeouts
//! included, are handed to whoever is waiting and never cached.
//!
//! A search takes one of `compute_concurrency` slots for as long as it
//! runs, after its persistent-cache read misses, which bounds how many run
//! at once. When every slot is taken it joins a first-come, first-served
//! queue of at most `search_queue` searches and keeps its place there for
//! as long as someone keeps asking about it; a `202` says how many searches
//! are ahead of it. A search that finds the queue full is refused at once
//! as busy. Programs that search through `/mcp` wait in a shorter queue of
//! their own (`agent_queue`): a freed slot goes to a waiting reader first,
//! and agents never hold the last slot unless there is only one. A reader
//! who asks for a search an agent has queued moves it to the readers'
//! queue. A computation that nobody has waited on for `abandon_after`
//! (15 s) is cancelled, so a visitor who changes the search or leaves frees
//! its slot or its place in the queue. The warm-up has a slot of its own.
//! All of this is per replica (06 §6.6): a request that reaches another
//! replica starts or queues the search there afresh.

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use futures::future::{BoxFuture, Shared};
use tokio::sync::{oneshot, Semaphore};
use tokio::time::Instant;

use crate::error::ApiError;

/// The result of one computation, shared by everyone waiting on it.
pub(crate) type Flight = Shared<BoxFuture<'static, Result<Made, ApiError>>>;

/// A response body, and whether it may be kept: a cache holds a body for as
/// long as its version is served, so one made while something it wanted to
/// name couldn't be asked is given to those who wait or poll for it, and no
/// cache holds it.
#[derive(Clone, Debug)]
pub(crate) struct Made {
    pub(crate) body: Arc<Vec<u8>>,
    pub(crate) keep: bool,
}

/// A computation in flight and who is waiting on it.
#[derive(Clone)]
pub(crate) struct Entry {
    pub(crate) flight: Flight,
    pub(crate) interest: Arc<Interest>,
    pub(crate) spot: Arc<Spot>,
}

/// Who a search is for. People using the site go before the programs that
/// search through `/mcp` (#2969).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Asker {
    Reader,
    Agent,
}

impl Asker {
    /// Its name in the metrics.
    pub(crate) fn label(self) -> &'static str {
        match self {
            Asker::Reader => "reader",
            Asker::Agent => "agent",
        }
    }
}

/// Where a search computation is on its way to a slot, and who it is for.
/// Locked only on its own or after [`Flights::slots`], never before it.
pub(crate) struct Spot(Mutex<Turn>);

struct Turn {
    asker: Asker,
    /// When it asked for a slot. From then on only its ticket says whether
    /// it is still waiting.
    asked: Option<Instant>,
    /// A reader wanted it before it asked for one.
    reader_wants: bool,
    /// Its place in the queue while it waits there.
    ticket: Option<u64>,
    /// Since when it has waited as what it is now.
    since: Instant,
}

impl Spot {
    pub(crate) fn new(asker: Asker) -> Self {
        Self(Mutex::new(Turn {
            asker,
            asked: None,
            reader_wants: false,
            ticket: None,
            since: Instant::now(),
        }))
    }

    fn turn(&self) -> MutexGuard<'_, Turn> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Who the search is for: a reader too once one has asked for an
    /// agent's search before it got its slot.
    pub(crate) fn asker(&self) -> Asker {
        self.turn().asker
    }

    /// Since when it has waited for a slot, counted from the reader's
    /// request if one moved it to the readers' queue.
    pub(crate) fn since(&self) -> Instant {
        self.turn().since
    }

    /// How long ago it asked for a slot, whoever it was for then.
    pub(crate) fn queued_for(&self) -> Duration {
        self.turn().asked.map_or(Duration::ZERO, |at| at.elapsed())
    }
}

/// How many requests wait on a computation, and since when none has; and how
/// long readers among them have waited, whoever's slot it runs in.
pub(crate) struct Interest {
    waiting: Mutex<Waiting>,
    /// How long after its last request someone may still ask again.
    grace: Duration,
}

struct Waiting {
    waiters: usize,
    last_left: Instant,
    /// Abandoned: no request may wait on it any more.
    closed: bool,
    /// When each reader's request waiting now was made.
    readers: Vec<Instant>,
    /// The longest a reader's request that has left had waited, if one has.
    longest: Option<Duration>,
    /// An agent has asked for it.
    agent: bool,
    /// Readers asking again and again count as one wait. Requests don't say
    /// who asks, so two readers who want the same search within the grace
    /// time count as one wait as well.
    visit: Option<Visit>,
}

/// Readers waiting or asking again within the grace time, without a break.
struct Visit {
    since: Instant,
    last_seen: Instant,
}

impl Waiting {
    /// How long readers have been waiting or asking again until now.
    fn visit(&self, grace: Duration) -> Option<Duration> {
        self.visit
            .as_ref()
            .filter(|v| !self.readers.is_empty() || v.last_seen.elapsed() < grace)
            .map(|v| v.since.elapsed())
    }

    fn reader_asked(&mut self, at: Instant, grace: Duration) {
        let going_on = self.visit(grace).is_some();
        let since = match &self.visit {
            Some(v) if going_on => v.since.min(at),
            _ => at,
        };
        self.visit = Some(Visit {
            since,
            last_seen: Instant::now(),
        });
    }
}

impl Interest {
    /// For a computation `asker` starts now.
    pub(crate) fn new(asker: Asker, grace: Duration) -> Arc<Self> {
        let now = Instant::now();
        Arc::new(Self {
            waiting: Mutex::new(Waiting {
                waiters: 0,
                last_left: now,
                closed: false,
                readers: Vec::new(),
                longest: None,
                agent: asker == Asker::Agent,
                visit: (asker == Asker::Reader).then_some(Visit {
                    since: now,
                    last_seen: now,
                }),
            }),
            grace,
        })
    }

    fn lock(&self) -> MutexGuard<'_, Waiting> {
        self.waiting.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Count a request made at `at` as waiting until the guard drops. `by` is
    /// `None` for the warm-up's own. Returns `None` if the computation has been
    /// abandoned (the request should ask again).
    pub(crate) fn watch(self: &Arc<Self>, by: Option<Asker>, at: Instant) -> Option<Watching> {
        let mut w = self.lock();
        if w.closed {
            return None;
        }
        w.waiters += 1;
        match by {
            Some(Asker::Reader) => {
                w.reader_asked(at, self.grace);
                w.readers.push(at);
            }
            Some(Asker::Agent) => w.agent = true,
            None => {}
        }
        Some(Watching {
            interest: self.clone(),
            reader: (by == Some(Asker::Reader)).then_some(at),
        })
    }

    /// A reader asks for the computation now and is about to wait on it.
    pub(crate) fn reader_asked(&self) {
        self.lock().reader_asked(Instant::now(), self.grace);
    }

    /// Who a search that wanted a slot for `queued` waited for, and how long
    /// they waited: readers from their own request, if any wants it now,
    /// else an agent if one asked for it.
    pub(crate) fn queue_wait(&self, queued: Duration) -> Option<(Asker, Duration)> {
        let w = self.lock();
        match w.visit(self.grace) {
            Some(waited) => Some((Asker::Reader, waited.min(queued))),
            None => w.agent.then_some((Asker::Agent, queued)),
        }
    }

    /// Who a search that began at `started` and has now ended was slow for,
    /// if anyone: a reader when one's request waited for `wait`, else an
    /// agent that asked for it, if the whole search took that long. A search
    /// that got no slot (`busy`) is slow for a reader if one still wants it,
    /// else for an agent that asked for it.
    pub(crate) fn slow_for(&self, started: Instant, wait: Duration, busy: bool) -> Option<Asker> {
        let w = self.lock();
        let waited = w.readers.iter().map(|at| at.elapsed()).chain(w.longest);
        if waited.max().is_some_and(|waited| waited >= wait)
            || (busy && w.visit(self.grace).is_some())
        {
            Some(Asker::Reader)
        } else if w.agent && (busy || started.elapsed() >= wait) {
            Some(Asker::Agent)
        } else {
            None
        }
    }

    /// If nobody has waited on the computation for the grace time, close it
    /// to new waiters and say so. One lock covers the check and the close,
    /// so a request can't start waiting on a computation that is being
    /// cancelled.
    pub(crate) fn abandon_if_idle(&self) -> bool {
        let mut w = self.lock();
        if w.waiters == 0 && w.last_left.elapsed() >= self.grace {
            w.closed = true;
        }
        w.closed
    }
}

/// One request waiting on a computation (see [`Interest::watch`]).
pub(crate) struct Watching {
    interest: Arc<Interest>,
    reader: Option<Instant>,
}

impl Drop for Watching {
    fn drop(&mut self) {
        let mut w = self.interest.lock();
        let now = Instant::now();
        w.waiters -= 1;
        w.last_left = now;
        let Some(at) = self.reader else {
            return;
        };
        if let Some(i) = w.readers.iter().position(|r| *r == at) {
            w.readers.swap_remove(i);
        }
        w.longest = w.longest.max(Some(now - at));
        if let Some(visit) = &mut w.visit {
            visit.last_seen = now;
        }
    }
}

pub struct Flights {
    running: Mutex<HashMap<String, Entry>>,
    /// Slots for visitors' search computations and the queue for them,
    /// under one lock, so the queue alone decides who gets a freed slot.
    slots: Mutex<Slots>,
    /// How many slots `slots` has in all.
    search_slots: usize,
    /// The warm-up's own slot, so visitors' searches can't starve it (it
    /// runs one query at a time anyway).
    pub(crate) warm_up_slot: Arc<Semaphore>,
    next_ticket: AtomicU64,
    /// Readers' and agents' searches allowed to wait, each in its own queue.
    max_queue: usize,
    max_agent_queue: usize,
}

struct Slots {
    free: usize,
    /// Slots agents' searches hold now, and the most they may hold.
    agents_running: usize,
    agent_slots: usize,
    /// The searches waiting for a slot, by ticket (lower is earlier).
    readers: Queue,
    agents: Queue,
}

/// Waiting searches by ticket, each with the channel its slot is handed
/// over on.
type Queue = BTreeMap<u64, oneshot::Sender<()>>;

impl Slots {
    fn take(&mut self, asker: Asker) {
        self.free -= 1;
        if asker == Asker::Agent {
            self.agents_running += 1;
        }
    }

    /// Take back a slot `asker`'s search held, and hand it on.
    fn release(&mut self, asker: Asker) {
        self.free += 1;
        if asker == Asker::Agent {
            self.agents_running -= 1;
        }
        self.hand_on();
    }

    /// Hand free slots to the earliest waiting readers, then to the
    /// earliest waiting agents, up to the agents' share.
    fn hand_on(&mut self) {
        while self.free > 0 {
            let (asker, next) = if let Some((_, wake)) = self.readers.pop_first() {
                (Asker::Reader, wake)
            } else if self.agents_running < self.agent_slots {
                match self.agents.pop_first() {
                    Some((_, wake)) => (Asker::Agent, wake),
                    None => return,
                }
            } else {
                return;
            };
            self.take(asker);
            // If the send fails, that search is being cancelled: its
            // `Place`, dropped with it, finds its ticket gone and the slot
            // not taken, and releases the slot. Releasing it here as well
            // would free it twice.
            let _ = next.send(());
        }
    }

    fn queued(&self) -> usize {
        self.readers.len() + self.agents.len()
    }
}

impl Flights {
    pub(crate) fn new(search_slots: usize, max_queue: usize, max_agent_queue: usize) -> Self {
        let search_slots = search_slots.max(1);
        Self {
            running: Mutex::new(HashMap::new()),
            slots: Mutex::new(Slots {
                free: search_slots,
                agents_running: 0,
                // One slot is always left to readers, if there is another.
                agent_slots: (search_slots - 1).max(1),
                readers: Queue::new(),
                agents: Queue::new(),
            }),
            search_slots,
            warm_up_slot: Arc::new(Semaphore::new(1)),
            next_ticket: AtomicU64::new(0),
            max_queue,
            max_agent_queue,
        }
    }

    /// The slots, even if a thread panicked while holding them: every
    /// change to them leaves them consistent.
    fn slots(&self) -> MutexGuard<'_, Slots> {
        self.slots.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// [`Self::slot`], waiting at most `limit` and busy past that. The time
    /// starts again when a reader moves the search to the readers' queue.
    pub(crate) async fn slot_within<'a>(
        &'a self,
        spot: &Spot,
        limit: Duration,
    ) -> Result<SearchSlot<'a>, ApiError> {
        let slot = self.slot(spot);
        tokio::pin!(slot);
        loop {
            let end = spot.since() + limit;
            match tokio::time::timeout_at(end, slot.as_mut()).await {
                Ok(slot) => return slot,
                Err(_) if spot.since() + limit > end => {}
                Err(_) => return Err(ApiError::Busy),
            }
        }
    }

    /// A slot for a visitor's search: at once if one is free for it and
    /// nobody it must wait for is waiting, else after the searches queued
    /// before it, holding `spot`'s place in the queue meanwhile (cancelling
    /// the wait gives the place up). Busy when its queue is full.
    pub(crate) async fn slot<'a>(&'a self, spot: &Spot) -> Result<SearchSlot<'a>, ApiError> {
        let handed = {
            let mut slots = self.slots();
            let mut turn = spot.turn();
            let now = Instant::now();
            turn.asked = Some(now);
            turn.since = now;
            // A full readers' queue leaves it an agent's, with a place in
            // the agents' queue if there is one.
            if turn.reader_wants && (slots.free > 0 || slots.readers.len() < self.max_queue) {
                turn.asker = Asker::Reader;
            }
            let asker = turn.asker;
            // A slot is free only while no reader waits (`hand_on`).
            let now = slots.free > 0
                && match asker {
                    Asker::Reader => true,
                    Asker::Agent => {
                        slots.agents.is_empty() && slots.agents_running < slots.agent_slots
                    }
                };
            if now {
                slots.take(asker);
                return Ok(SearchSlot {
                    flights: self,
                    asker,
                });
            }
            let (queue, most) = match asker {
                Asker::Reader => (&mut slots.readers, self.max_queue),
                Asker::Agent => (&mut slots.agents, self.max_agent_queue),
            };
            if queue.len() >= most {
                return Err(ApiError::Busy);
            }
            let ticket = self.ticket();
            let (wake, handed) = oneshot::channel();
            queue.insert(ticket, wake);
            turn.ticket = Some(ticket);
            handed
        };
        let mut place = Place {
            flights: self,
            spot,
            taken: false,
        };
        // The sender is dropped only after a send or with the place itself.
        handed.await.map_err(|e| ApiError::Backend(e.to_string()))?;
        place.taken = true;
        Ok(SearchSlot {
            flights: self,
            asker: spot.asker(),
        })
    }

    fn ticket(&self) -> u64 {
        self.next_ticket.fetch_add(1, Ordering::SeqCst)
    }

    /// A reader has asked for the search at `spot`. If it is an agent's and
    /// has no slot yet, it becomes a reader's, at the back of the readers'
    /// queue. While that queue is full it stays where it is, and the
    /// reader's next request tries again.
    pub(crate) fn asked_by_reader(&self, spot: &Spot) {
        let mut slots = self.slots();
        let mut turn = spot.turn();
        if turn.asker == Asker::Reader {
            return;
        }
        if turn.asked.is_none() {
            turn.reader_wants = true;
            return;
        }
        if slots.free == 0 && slots.readers.len() >= self.max_queue {
            return;
        }
        // None once it has been handed a slot: that one stays an agent's.
        let Some(wake) = turn.ticket.and_then(|t| slots.agents.remove(&t)) else {
            return;
        };
        let ticket = self.ticket();
        slots.readers.insert(ticket, wake);
        turn.asker = Asker::Reader;
        turn.ticket = Some(ticket);
        turn.since = Instant::now();
        // A slot agents may not take can be free.
        slots.hand_on();
    }

    /// How many searches are ahead of this one in the queue for a slot;
    /// `None` once it has left the queue (or never joined it).
    pub(crate) fn ahead(&self, spot: &Spot) -> Option<usize> {
        let slots = self.slots();
        let turn = spot.turn();
        let ticket = turn.ticket?;
        Some(match turn.asker {
            Asker::Reader => slots.readers.range(..ticket).count(),
            Asker::Agent => slots.readers.len() + slots.agents.range(..ticket).count(),
        })
    }

    /// The map, even if a thread panicked while holding it: every change
    /// to it is a single insert or remove, so it is never half-updated.
    pub(crate) fn lock(&self) -> MutexGuard<'_, HashMap<String, Entry>> {
        self.running.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The computation running for `key`, if any.
    pub(crate) fn get(&self, key: &str) -> Option<Entry> {
        self.lock().get(key).cloned()
    }

    /// Computations running now.
    pub fn len(&self) -> usize {
        self.lock().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Search slots free now.
    pub fn free_slots(&self) -> usize {
        self.slots().free
    }

    /// Searches waiting for a slot now.
    pub fn queued(&self) -> usize {
        self.slots().queued()
    }

    /// Visitors' searches running or waiting for a slot now. The warm-up's
    /// own slot isn't one of these, so its searches don't count.
    pub fn visitor_searches(&self) -> usize {
        let slots = self.slots();
        self.search_slots.saturating_sub(slots.free) + slots.queued()
    }
}

/// A visitor's search slot, handed on to the next search in the queue (or
/// freed) when dropped.
pub(crate) struct SearchSlot<'a> {
    flights: &'a Flights,
    asker: Asker,
}

impl Drop for SearchSlot<'_> {
    fn drop(&mut self) {
        self.flights.slots().release(self.asker);
    }
}

/// A search's place in the queue, given up when it gets its slot or stops
/// waiting. A slot handed to a search that stopped waiting before taking it
/// goes on to the next.
struct Place<'a> {
    flights: &'a Flights,
    spot: &'a Spot,
    taken: bool,
}

impl Drop for Place<'_> {
    fn drop(&mut self) {
        let mut slots = self.flights.slots();
        let mut turn = self.spot.turn();
        let Some(ticket) = turn.ticket.take() else {
            return;
        };
        let waiting = match turn.asker {
            Asker::Reader => slots.readers.remove(&ticket),
            Asker::Agent => slots.agents.remove(&ticket),
        };
        if waiting.is_none() && !self.taken {
            slots.release(turn.asker);
        }
    }
}

/// Removes a computation's entry when its task ends, however it ends (a
/// panic included), so a key can never be stuck on a dead computation.
pub(crate) struct Landing {
    pub(crate) state: Arc<crate::AppState>,
    pub(crate) key: String,
}

impl Drop for Landing {
    fn drop(&mut self) {
        self.state.flights.lock().remove(&self.key);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reader() -> Spot {
        Spot::new(Asker::Reader)
    }

    fn agent() -> Spot {
        Spot::new(Asker::Agent)
    }

    /// Waits until `n` searches are queued.
    async fn queued(flights: &Flights, n: usize) {
        while flights.queued() < n {
            tokio::task::yield_now().await;
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn slots_go_to_waiting_searches_in_ticket_order() {
        let flights = Arc::new(Flights::new(1, 64, 2));
        let held = flights.slot(&reader()).await.unwrap();
        let order = Arc::new(Mutex::new(Vec::new()));
        let mut waiting = Vec::new();
        for i in 0..32 {
            let (mine, order) = (flights.clone(), order.clone());
            waiting.push(tokio::spawn(async move {
                let spot = reader();
                let slot = mine.slot(&spot).await.unwrap();
                order.lock().unwrap().push(i);
                // Hold it a moment, so the next one really waits for it.
                tokio::task::yield_now().await;
                drop(slot);
            }));
            queued(&flights, i + 1).await;
        }
        drop(held);
        for w in waiting {
            w.await.unwrap();
        }
        assert_eq!(*order.lock().unwrap(), (0..32).collect::<Vec<_>>());
        assert_eq!(flights.free_slots(), 1);
        assert_eq!(flights.queued(), 0);
    }

    #[tokio::test]
    async fn a_new_search_never_takes_a_slot_ahead_of_one_waiting() {
        let flights = Arc::new(Flights::new(1, 8, 2));
        let held = flights.slot(&reader()).await.unwrap();
        let first = tokio::spawn({
            let flights = flights.clone();
            async move {
                let spot = reader();
                let _slot = flights.slot(&spot).await.unwrap();
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        });
        queued(&flights, 1).await;
        drop(held);
        // The freed slot went straight to the waiting search.
        assert_eq!(flights.free_slots(), 0);
        let spot = reader();
        let late = flights.slot(&spot);
        tokio::pin!(late);
        assert!(futures::poll!(late.as_mut()).is_pending());
        assert_eq!(flights.ahead(&spot), Some(0));
        first.await.unwrap();
        drop(late.await.unwrap());
        assert_eq!(flights.free_slots(), 1);
    }

    #[tokio::test]
    async fn a_slot_handed_to_a_search_that_stopped_waiting_goes_on() {
        let flights = Flights::new(1, 8, 2);
        let held = flights.slot(&reader()).await.unwrap();
        let (gone, next) = (reader(), reader());
        let mut gone_wait = Box::pin(flights.slot(&gone));
        let mut next_wait = Box::pin(flights.slot(&next));
        assert!(futures::poll!(gone_wait.as_mut()).is_pending());
        assert!(futures::poll!(next_wait.as_mut()).is_pending());
        assert_eq!(flights.ahead(&next), Some(1));
        // The slot is handed to `gone`, which is cancelled before it takes it.
        drop(held);
        drop(gone_wait);
        assert_eq!(flights.ahead(&gone), None);
        let slot = next_wait.await.unwrap();
        assert_eq!(flights.queued(), 0);
        drop(slot);
        assert_eq!(flights.free_slots(), 1);
    }

    #[test]
    fn a_slot_whose_handover_fails_is_freed_once() {
        let flights = Flights::new(1, 8, 2);
        let mut slots = flights.slots();
        slots.free = 0;
        let (wake, handed) = oneshot::channel();
        slots.readers.insert(7, wake);
        drop(slots);
        let spot = reader();
        spot.turn().ticket = Some(7);
        let place = Place {
            flights: &flights,
            spot: &spot,
            taken: false,
        };
        // The waiting search is cancelled: its receiver goes first, then
        // the slot is released (the send fails), then its place goes.
        drop(handed);
        drop(SearchSlot {
            flights: &flights,
            asker: Asker::Reader,
        });
        assert_eq!(flights.free_slots(), 0, "the failed send freed nothing");
        drop(place);
        assert_eq!(flights.free_slots(), 1, "the place freed it, once");
    }

    #[tokio::test]
    async fn visitor_searches_count_the_running_and_the_queued_not_the_warm_up() {
        let flights = Flights::new(2, 8, 2);
        assert_eq!(flights.visitor_searches(), 0);
        let _warm_up = flights.warm_up_slot.clone().acquire_owned().await.unwrap();
        assert_eq!(flights.visitor_searches(), 0, "the warm-up's slot");
        let first = flights.slot(&reader()).await.unwrap();
        assert_eq!(flights.visitor_searches(), 1);
        let second = flights.slot(&reader()).await.unwrap();
        let spot = reader();
        let wait = flights.slot(&spot);
        tokio::pin!(wait);
        assert!(futures::poll!(wait.as_mut()).is_pending());
        assert_eq!(flights.visitor_searches(), 3, "two running, one queued");
        drop(first);
        let third = wait.await.unwrap();
        assert_eq!(flights.visitor_searches(), 2);
        drop((second, third));
        assert_eq!(flights.visitor_searches(), 0);
    }

    #[tokio::test]
    async fn a_full_queue_is_busy() {
        let flights = Flights::new(1, 1, 2);
        let _held = flights.slot(&reader()).await.unwrap();
        let spot = reader();
        let wait = flights.slot(&spot);
        tokio::pin!(wait);
        assert!(futures::poll!(wait.as_mut()).is_pending());
        assert!(matches!(flights.slot(&reader()).await, Err(ApiError::Busy)));
    }

    /// Starts waiting for a slot; the search must have to wait.
    macro_rules! wait_for_slot {
        ($flights:expr, $spot:expr) => {{
            let mut wait = Box::pin($flights.slot($spot));
            assert!(futures::poll!(wait.as_mut()).is_pending());
            wait
        }};
    }

    #[tokio::test]
    async fn a_freed_slot_goes_to_a_waiting_reader_before_an_earlier_agent() {
        let flights = Flights::new(1, 8, 2);
        let held = flights.slot(&agent()).await.unwrap();
        let (program, person) = (agent(), reader());
        let program_wait = wait_for_slot!(flights, &program);
        assert_eq!(flights.ahead(&program), Some(0));
        let person_wait = wait_for_slot!(flights, &person);
        assert_eq!(flights.ahead(&person), Some(0));
        assert_eq!(flights.ahead(&program), Some(1), "behind the reader");
        drop(held);
        let slot = person_wait.await.unwrap();
        assert_eq!(flights.ahead(&program), Some(0));
        drop(slot);
        drop(program_wait.await.unwrap());
        assert_eq!(flights.free_slots(), 1);
    }

    #[tokio::test]
    async fn agents_leave_a_slot_to_readers_and_get_theirs_back() {
        let flights = Flights::new(2, 8, 2);
        let first = flights.slot(&agent()).await.unwrap();
        let spot = agent();
        let wait = wait_for_slot!(flights, &spot);
        assert_eq!(flights.free_slots(), 1, "left to readers");
        let person = flights.slot(&reader()).await.unwrap();
        assert_eq!(flights.free_slots(), 0);
        drop(person);
        assert_eq!(flights.free_slots(), 1, "still not the second agent's");
        drop(first);
        drop(wait.await.unwrap());
        assert_eq!(flights.free_slots(), 2);
        // The share is whole again, also after a slot handed over in vain.
        let held = flights.slot(&agent()).await.unwrap();
        let gone = agent();
        let gone_wait = wait_for_slot!(flights, &gone);
        drop(held);
        drop(gone_wait);
        drop(flights.slot(&agent()).await.unwrap());
        assert_eq!(flights.free_slots(), 2);
    }

    #[tokio::test]
    async fn agents_cannot_fill_the_readers_queue() {
        let flights = Flights::new(1, 1, 1);
        let _held = flights.slot(&reader()).await.unwrap();
        let (program, person) = (agent(), reader());
        let _program = wait_for_slot!(flights, &program);
        assert!(matches!(flights.slot(&agent()).await, Err(ApiError::Busy)));
        let _person = wait_for_slot!(flights, &person);
        assert!(matches!(flights.slot(&reader()).await, Err(ApiError::Busy)));
        assert_eq!(flights.queued(), 2);
    }

    #[tokio::test]
    async fn a_reader_moves_an_agents_queued_search_to_the_readers_queue() {
        let flights = Flights::new(1, 2, 2);
        let held = flights.slot(&reader()).await.unwrap();
        let (wanted, other, person) = (agent(), agent(), reader());
        let _other = wait_for_slot!(flights, &other);
        let wanted_wait = wait_for_slot!(flights, &wanted);
        let _person = wait_for_slot!(flights, &person);
        assert_eq!(flights.ahead(&wanted), Some(2));
        flights.asked_by_reader(&wanted);
        assert_eq!(wanted.asker(), Asker::Reader);
        assert_eq!(
            flights.ahead(&wanted),
            Some(1),
            "after the reader before it"
        );
        assert_eq!(flights.ahead(&other), Some(2));
        // Asking again changes nothing.
        flights.asked_by_reader(&wanted);
        assert_eq!(flights.ahead(&wanted), Some(1));
        // The readers' queue is full now: the other one stays an agent's.
        flights.asked_by_reader(&other);
        assert_eq!(other.asker(), Asker::Agent);
        drop(_person);
        drop(held);
        drop(wanted_wait.await.unwrap());
    }

    #[tokio::test]
    async fn a_reader_gets_an_agents_queued_search_the_slot_agents_may_not_take() {
        let flights = Flights::new(2, 0, 2);
        let running = agent();
        let _first = flights.slot(&running).await.unwrap();
        let wanted = agent();
        let wait = wait_for_slot!(flights, &wanted);
        // A search that has its slot stays what it was.
        flights.asked_by_reader(&running);
        assert_eq!(running.asker(), Asker::Agent);
        flights.asked_by_reader(&wanted);
        let slot = wait.await.unwrap();
        assert_eq!(flights.free_slots(), 0);
        drop(slot);
        assert_eq!(flights.free_slots(), 1);
    }

    #[tokio::test]
    async fn a_search_a_reader_asks_for_before_it_needs_a_slot_is_a_readers() {
        let flights = Flights::new(2, 8, 2);
        let _first = flights.slot(&agent()).await.unwrap();
        let spot = agent();
        flights.asked_by_reader(&spot);
        drop(flights.slot(&spot).await.unwrap());
        assert_eq!(flights.free_slots(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn the_wait_limit_starts_again_when_a_reader_takes_a_search_over() {
        let flights = Flights::new(1, 8, 2);
        let _held = flights.slot(&reader()).await.unwrap();
        let limit = Duration::from_secs(10);
        let started = Instant::now();
        let (left, wanted) = (agent(), agent());
        let busy = flights.slot_within(&left, limit);
        let wait = flights.slot_within(&wanted, limit);
        let take_over = async {
            tokio::time::sleep(Duration::from_secs(8)).await;
            flights.asked_by_reader(&wanted);
        };
        let (left, wanted, ()) = tokio::join!(
            async { (busy.await.err(), started.elapsed().as_secs()) },
            async { (wait.await.err(), started.elapsed().as_secs()) },
            take_over
        );
        assert!(matches!(left, (Some(ApiError::Busy), 10)));
        assert!(matches!(wanted, (Some(ApiError::Busy), 18)));
        assert_eq!(flights.queued(), 0);
    }

    #[tokio::test]
    async fn a_search_a_reader_asks_for_early_stays_an_agents_when_readers_queue_is_full() {
        let flights = Flights::new(1, 1, 1);
        let held = flights.slot(&reader()).await.unwrap();
        let (person, spot) = (reader(), agent());
        let first = wait_for_slot!(flights, &person);
        flights.asked_by_reader(&spot);
        let wait = wait_for_slot!(flights, &spot);
        assert_eq!(spot.asker(), Asker::Agent);
        drop(held);
        drop(first.await.unwrap());
        drop(wait.await.unwrap());
        assert_eq!(flights.free_slots(), 1);
    }

    const WAIT: Duration = Duration::from_secs(60);
    const GRACE: Duration = Duration::from_secs(15);
    const LONG: Duration = Duration::from_secs(600);

    async fn pass(secs: u64) {
        tokio::time::advance(Duration::from_secs(secs)).await;
    }

    #[tokio::test(start_paused = true)]
    async fn a_search_is_slow_for_a_reader_from_when_the_reader_asked() {
        let started = Instant::now();
        let interest = Interest::new(Asker::Agent, GRACE);
        let _program = interest.watch(Some(Asker::Agent), Instant::now()).unwrap();
        pass(50).await;
        assert_eq!(interest.slow_for(started, WAIT, false), None);
        assert_eq!(interest.slow_for(started, WAIT, true), Some(Asker::Agent));
        assert_eq!(interest.queue_wait(LONG), Some((Asker::Agent, LONG)));
        let person = interest.watch(Some(Asker::Reader), Instant::now()).unwrap();
        pass(20).await;
        // 70 s in all, but the reader has waited for 20 s only.
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Agent));
        assert_eq!(interest.slow_for(started, WAIT, true), Some(Asker::Reader));
        assert_eq!(
            interest.queue_wait(LONG),
            Some((Asker::Reader, Duration::from_secs(20)))
        );
        pass(40).await;
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Reader));
        // It stays so after that reader has gone.
        drop(person);
        pass(100).await;
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Reader));
    }

    #[tokio::test(start_paused = true)]
    async fn a_reader_who_left_early_doesnt_count() {
        let started = Instant::now();
        let interest = Interest::new(Asker::Agent, GRACE);
        let _program = interest.watch(Some(Asker::Agent), Instant::now()).unwrap();
        let person = interest.watch(Some(Asker::Reader), Instant::now()).unwrap();
        pass(50).await;
        drop(person);
        pass(14).await;
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Agent));
        // The reader may still ask again.
        assert_eq!(interest.slow_for(started, WAIT, true), Some(Asker::Reader));
        pass(1).await;
        assert_eq!(interest.slow_for(started, WAIT, true), Some(Asker::Agent));
        assert_eq!(interest.queue_wait(LONG), Some((Asker::Agent, LONG)));
        // The next reader's wait is its own.
        let _next = interest.watch(Some(Asker::Reader), Instant::now()).unwrap();
        pass(5).await;
        assert_eq!(
            interest.queue_wait(LONG),
            Some((Asker::Reader, Duration::from_secs(5)))
        );
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Agent));
    }

    #[tokio::test(start_paused = true)]
    async fn a_reader_asking_again_goes_on_with_the_same_wait() {
        let interest = Interest::new(Asker::Reader, GRACE);
        let first = interest.watch(Some(Asker::Reader), Instant::now()).unwrap();
        pass(60).await;
        drop(first);
        pass(2).await;
        assert_eq!(
            interest.queue_wait(LONG),
            Some((Asker::Reader, Duration::from_secs(62)))
        );
        interest.reader_asked();
        pass(14).await;
        assert_eq!(
            interest.queue_wait(LONG),
            Some((Asker::Reader, Duration::from_secs(76)))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn a_queue_wait_is_counted_from_the_first_request_for_a_slot() {
        let flights = Flights::new(1, 1, 2);
        let _held = flights.slot(&reader()).await.unwrap();
        let (wanted, person) = (agent(), reader());
        assert_eq!(wanted.queued_for(), Duration::ZERO);
        let _wait = wait_for_slot!(flights, &wanted);
        let first = wait_for_slot!(flights, &person);
        pass(8).await;
        // No room among the readers yet, then there is.
        flights.asked_by_reader(&wanted);
        drop(first);
        pass(4).await;
        flights.asked_by_reader(&wanted);
        assert_eq!(wanted.asker(), Asker::Reader);
        assert_eq!(wanted.queued_for(), Duration::from_secs(12));
    }

    #[tokio::test(start_paused = true)]
    async fn a_search_only_a_reader_who_left_wanted_is_slow_for_nobody() {
        let started = Instant::now();
        let interest = Interest::new(Asker::Reader, GRACE);
        drop(interest.watch(Some(Asker::Reader), started).unwrap());
        pass(70).await;
        assert_eq!(interest.slow_for(started, WAIT, false), None);
        assert_eq!(interest.slow_for(started, WAIT, true), None);
        assert_eq!(interest.queue_wait(LONG), None);
        // A program that joins it is counted.
        drop(interest.watch(Some(Asker::Agent), Instant::now()).unwrap());
        assert_eq!(interest.slow_for(started, WAIT, false), Some(Asker::Agent));
    }

    #[tokio::test(start_paused = true)]
    async fn with_no_time_limit_an_agents_search_is_still_an_agents() {
        let started = Instant::now();
        let interest = Interest::new(Asker::Agent, GRACE);
        let none = Duration::ZERO;
        assert_eq!(interest.slow_for(started, none, true), Some(Asker::Agent));
        assert_eq!(interest.slow_for(started, none, false), Some(Asker::Agent));
    }
}
