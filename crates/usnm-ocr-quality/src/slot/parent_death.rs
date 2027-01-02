//! Ending a child process when the app that started it dies without stopping it.
use std::process::Command;

/// Has the kernel kill `cmd`'s process (SIGKILL) as soon as this process is gone, however it
/// ended: SIGKILL, a crash, or a plain SIGTERM runs no cleanup of ours. SIGKILL and not SIGTERM,
/// because a server can hang in its own teardown, and a stopped process acts on no other signal.
///
/// The signal fires when the *thread* that started the child ends, even if the process lives on.
/// Start `cmd` from a thread that lasts as long as the process.
///
/// Linux only. Elsewhere this does nothing.
#[cfg_attr(target_os = "linux", allow(unsafe_code))]
pub fn kill_with_parent(cmd: &mut Command) {
    #[cfg(target_os = "linux")]
    {
        use rustix::process::{getppid, set_parent_process_death_signal, Pid, Signal};
        use std::os::unix::process::CommandExt as _;

        let parent = Pid::from_raw(std::process::id() as i32);
        // SAFETY: the closure runs in the child between fork and exec, where only
        // async-signal-safe calls are allowed. It makes two system calls and builds its errors
        // from a number, so it neither allocates nor takes a lock.
        unsafe {
            cmd.pre_exec(move || {
                set_parent_process_death_signal(Some(Signal::KILL))?;
                // A parent that died before the call above sends no signal any more, but the
                // child has another parent by now.
                if getppid() != parent {
                    return Err(rustix::io::Errno::SRCH.into());
                }
                Ok(())
            });
        }
    }
    #[cfg(not(target_os = "linux"))]
    let _ = cmd;
}
