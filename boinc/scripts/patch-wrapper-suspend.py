#!/usr/bin/env python3
"""Make docker_wrapper stop a container's work where Podman can't pause it (#2796).

Podman pauses a container through its cgroup. The packaged Linux BOINC service has no systemd user
session, so its containers have no cgroup and `podman pause` fails. The stock wrapper then exits,
and the container keeps using the CPU while BOINC shows the task as suspended.

With this patch, when a pause fails for any reason, the wrapper:

1. on Linux, stops each of the container's processes with SIGSTOP and checks that they have stopped.
   Nothing is lost: SIGCONT lets them carry on, also after the wrapper has been restarted.
2. if that isn't possible, kills the container. It starts again from its checkpoint on resume.

The same is done when the client asks the wrapper to quit, stops answering, or sends it a signal.
A signal that comes while the wrapper waits for a Podman command no longer fails the task.
When none of this works, the wrapper reports that and keeps trying, and doesn't exit or end the task.
A container isn't started or resumed while the task is suspended, and a task that ends (an abort,
say) removes its container, also one that is still running or paused.

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build (build-mac-wrapper.sh),
after the other patches. check_wrapper_suspend.py runs the built wrapper with a real Podman, in CI too.
"""
import argparse
from pathlib import Path

FUNCTIONS = r'''// How the container's work was stopped. "running" is false unless this is WORK_RUNNING.
//
enum { WORK_RUNNING, WORK_PAUSED, WORK_FROZEN, WORK_KILLED };
static int work_state = WORK_RUNNING;

// The last try to stop the work failed, so it may still be going on
//
static bool stop_pending = false;

// The last try to resume the work failed, and may have done so in part
//
static bool resuming = false;

// A kill was tried since the work was last known to be going on
//
static bool kill_tried = false;

// Some processes may have a SIGSTOP from us
//
static bool sent_stop = false;

// How often in a row the container couldn't be resumed, and was seen to be still stopped
//
static int failed_resumes = 0;

// No container has run yet, so a signal can end the wrapper at once
//
static volatile bool nothing_started = false;

// Set once a pause has failed and a freeze worked, so the pause isn't tried each time
//
static bool cannot_pause = false;

// Tells the worker that a kill was for a suspend or an exit, so it doesn't count
// as one for memory (WRAPPER_SUSPENDED_FILE in crates/usnm-boinc/src/memgate.rs)
//
#define SUSPENDED_FILE "usnm_wrapper_suspended"

#ifndef _WIN32
extern bool pause_and_exit;
#endif

#ifdef __linux__
// Read a process's state letter, parent and name.
// Return 0, or 1 if the process is gone, or -1 if it can't be read.
//
static int read_proc(int pid, char &state, int &ppid, string &name) {
    char path[64], buf[1024];
    snprintf(path, sizeof(path), "/proc/%d/stat", pid);
    FILE *f = fopen(path, "r");
    if (!f) return (errno == ENOENT || errno == ESRCH) ? 1 : -1;
    errno = 0;
    size_t n = fread(buf, 1, sizeof(buf)-1, f);
    int err = errno;
    fclose(f);
    if (!n) return (err == ESRCH) ? 1 : -1;
    buf[n] = 0;
    // the name is in parentheses, and can contain spaces and parentheses
    char *p = strchr(buf, '('), *q = strrchr(buf, ')');
    if (!p || !q || q < p) return -1;
    name = string(p+1, q-p-1);
    return sscanf(q+1, " %c %d", &state, &ppid) == 2 ? 0 : -1;
}

// The process ID, on this computer, of the container's first process; 0 if unknown.
// Podman can be a client of another machine, whose process IDs mean nothing here,
// so check that the process is a child of the container's monitor.
//
static int container_pid() {
    char cmd[1024], state;
    vector<string> out;
    int pid, conmon, ppid, x;
    string name;

    snprintf(cmd, sizeof(cmd),
        "inspect --format \"{{.State.Pid}} {{.State.ConmonPid}}\" %s", container_name
    );
    if (docker_conn.command(cmd, out, verbose_all())) return 0;
    for (const string& line: out) {
        if (sscanf(line.c_str(), "%d %d", &pid, &conmon) != 2) continue;
        if (pid <= 1 || conmon <= 1) return 0;
        if (read_proc(pid, state, ppid, name) || ppid != conmon) return 0;
        if (read_proc(conmon, state, x, name) || name != "conmon") return 0;
        return pid;
    }
    return 0;
}

// List the given process and all its descendants, parents first.
// Return nonzero if the list may not be complete.
//
static int process_tree(int root, vector<int> &tree) {
    vector<std::pair<int, int> > procs;
    tree.assign(1, root);
    DIR *d = opendir("/proc");
    if (!d) return -1;
    int retval = 0;
    while (1) {
        errno = 0;
        struct dirent *e = readdir(d);
        if (!e) {
            if (errno) retval = -1;
            break;
        }
        int pid = atoi(e->d_name), ppid;
        char state;
        string name;
        if (pid <= 0) continue;
        int r = read_proc(pid, state, ppid, name);
        if (r < 0) retval = -1;
        if (!r) procs.push_back(std::make_pair(pid, ppid));
    }
    closedir(d);
    for (size_t i=0; i<tree.size(); i++) {
        for (const std::pair<int, int>& p: procs) {
            if (p.second == tree[i]) tree.push_back(p.first);
        }
    }
    return retval;
}

// Let the processes that freeze_container() stopped carry on. Return 0 only if all can.
//
static int continue_processes(int root) {
    vector<int> tree;
    int retval = process_tree(root, tree);
    for (int pid: tree) {
        if (kill(pid, SIGCONT) && errno != ESRCH) retval = -1;
    }
    if (!retval) sent_stop = false;
    return retval;
}

static double monotonic_seconds() {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

// Stop all the container's processes. Return 0 only if they have all stopped.
//
static int freeze_container() {
    int root = container_pid();
    if (!root) return -1;
    // A process can start another while we read the list, and end before we get to it.
    // So all must have stopped in two complete lists in a row that are the same.
    // Stop a process only once its parent has stopped: a parent that has just started a program
    // (vfork) can't stop until the child runs it, and a stopped child never does.
    // That takes a pass for each generation, so the limit is a time and not a number of passes.
    vector<int> tree, stopped, moving;
    double deadline = monotonic_seconds() + 5;
    do {
        moving.clear();
        if (process_tree(root, tree)) break;
        for (int pid: tree) {
            char state;
            int ppid;
            string name;
            int retval = read_proc(pid, state, ppid, name);
            if (retval < 0) {
                continue_processes(root);
                return -1;
            }
            if (pid != root && (retval == 1 || state == 'Z' || state == 'X')) continue;
            bool parent_moves = false;
            for (int m: moving) parent_moves |= !retval && m == ppid;
            if (!retval && state == 'T' && !parent_moves) continue;
            moving.push_back(pid);
            if (parent_moves) {
                // An earlier wrapper may have stopped the child first
                if (state == 'T') kill(pid, SIGCONT);
                continue;
            }
            sent_stop = true;
            if (kill(pid, SIGSTOP) && errno != ESRCH) {
                fprintf(stderr, "can't stop process %d: %s\n", pid, strerror(errno));
                continue_processes(root);
                return -1;
            }
        }
        if (moving.empty()) {
            if (tree == stopped) {
                sent_stop = true;
                return 0;
            }
            stopped = tree;
        } else {
            stopped.clear();
            usleep(10000);
        }
    } while (monotonic_seconds() < deadline);
    continue_processes(root);
    return -1;
}

// An earlier wrapper stopped at least one process. That need not be the first one, which can't
// stop while a child that it has just started (vfork) is stopped.
//
static bool container_frozen() {
    int root = container_pid();
    if (!root) return false;
    vector<int> tree;
    process_tree(root, tree);
    for (int pid: tree) {
        char state;
        int ppid;
        string name;
        if (!read_proc(pid, state, ppid, name) && state == 'T') return true;
    }
    return false;
}

static int thaw_container() {
    int root = container_pid();
    return root ? continue_processes(root) : -1;
}

// Podman names the container's first process, and there is no such process. Only for a Podman on
// this computer: a remote one's process numbers say nothing here.
//
static bool container_dead() {
    char cmd[1024], state;
    vector<string> out;
    int pid, ppid;
    string name;

    strcpy(cmd, "info --format \"remote={{.Host.ServiceIsRemote}}\"");
    if (docker_conn.command(cmd, out, verbose_all())) return false;
    if (!output_has_str(out, "remote=false")) return false;
    out.clear();
    snprintf(cmd, sizeof(cmd), "inspect --format \"{{.State.Pid}}\" %s", container_name);
    if (docker_conn.command(cmd, out, verbose_all())) return false;
    for (const string& line: out) {
        if (sscanf(line.c_str(), "%d", &pid) == 1) {
            return pid > 1 && read_proc(pid, state, ppid, name) == 1;
        }
    }
    return false;
}
#else
static int freeze_container() { return -1; }
static bool container_frozen() { return false; }
static int thaw_container() { return -1; }
#endif

static void mark_suspended() {
    FILE *f = fopen(SUSPENDED_FILE, "w");
    if (f) fclose(f);
}

// The worker removes the mark when it starts a read, which it may do until it is dead.
// So make the mark again after the kill.
//
static int kill_container() {
    mark_suspended();
    int retval = container_op("kill");
    mark_suspended();
    if (!retval) sent_stop = false;
    return retval;
}

// When the BOINC service is stopped, all its processes are killed, and Podman may still take the
// container for running or paused. It then neither kills nor starts it. So make it again.
// Podman doesn't even remove one that it takes for paused, but it does rename it. The new name is
// still a BOINC one, so the client removes it once Podman can, which is after the computer restarts.
// It must not contain the old name: poll_app() takes any container whose name does for the task's.
// Return false, with nothing changed, if the container may be alive.
//
static bool replace_dead_container() {
    if (container_op("container rm --force")) {
#ifdef __linux__
        if (!container_dead()) return false;
        char cmd[1024];
        vector<string> out;
        snprintf(cmd, sizeof(cmd), "rename %s boinc__dead_%d__%s",
            container_name, (int)getpid(), container_name + strlen("boinc__")
        );
        if (checked_command(cmd, out, verbose_all())) return false;
#else
        return false;
#endif
    }
    fprintf(stderr, "removed the dead container; the task goes on from its checkpoint\n");
    // A worker that was still alive after kill_container() may have removed the mark
    mark_suspended();
    sent_stop = false;
    create_container();     // if that fails, so does the start
    return true;
}

static void work_stopped(int how) {
    if (how == WORK_KILLED) {
        mark_suspended();
        sent_stop = false;
    } else if (kill_tried) {
        remove(SUSPENDED_FILE);
    }
    work_state = how;
    running = stop_pending = resuming = kill_tried = false;
}

static bool is_up(int state) {
    return state == CONTAINER_RUNNING || state == CONTAINER_OTHER;
}

// Look at the container after a command that failed, as that may have worked all the same
//
static int check_work(int &state) {
    int retval = get_container_state(state);
    if (retval) return retval;
    if (state == CONTAINER_PAUSED) {
        work_stopped(WORK_PAUSED);
    } else if (state == CONTAINER_EXITED && kill_tried) {
        work_stopped(WORK_KILLED);
    }
    return 0;
}

// Stop the container's work: pause it, or else freeze its processes, or else kill it.
// Return nonzero if the work may still be going on.
//
static int stop_work() {
    int state;
    if (!running && !resuming) return 0;
    running = stop_pending = true;
    if (!cannot_pause && !container_op("pause")) {
        work_stopped(WORK_PAUSED);
        return 0;
    }
    if (!check_work(state)) {
        if (!running) return 0;
        if (!is_up(state)) {
            if (resuming && work_state == WORK_KILLED && state == CONTAINER_EXITED) {
                work_stopped(WORK_KILLED);      // it wasn't started again
                return 0;
            }
            // It finished by itself, which the main loop will see, or never started.
            work_state = WORK_RUNNING;
            stop_pending = resuming = false;
            return 0;
        }
    }
    if (!freeze_container()) {
        if (!cannot_pause) fprintf(stderr, "stopped the container's processes instead\n");
        cannot_pause = true;
        work_stopped(WORK_FROZEN);
        return 0;
    }
    kill_tried = true;
    int retval = kill_container();
    if (retval) return retval;
    fprintf(stderr, "killed the container; it will start again from its checkpoint\n");
    work_stopped(WORK_KILLED);
    return 0;
}

// The wrapper is about to exit, and then nothing can stop the container.
// So stay until it has stopped, or until the client kills the wrapper.
//
static void stop_work_and_exit() {
    for (int i=0; stop_work(); i++) {
        fprintf(stderr, "can't stop the container; not exiting yet\n");
        boinc_sleep(i<20 ? 1 : i<100 ? 5 : 60);
    }
    exit(0);
}

// Undo stop_work(). Return 0 also if that has to be tried again: then "running" is false,
// or stop_pending is still set. Return nonzero if it fails for good, with the work stopped.
//
static int resume_work() {
    int retval = 0, state;
    if (stop_pending) {
        // The client resumed the task before we could stop the work.
        if (check_work(state)) return 0;
        if (running && !resuming) work_state = WORK_RUNNING;
    }
    running = stop_pending = false;
    resuming = true;
    if (work_state == WORK_PAUSED) {
        retval = container_op("unpause");
    } else if (work_state == WORK_KILLED) {
        retval = container_op("start");
    }
    if (retval) {
#ifndef _WIN32
        if (pause_and_exit) stop_work_and_exit();
#endif
        if (check_work(state)) {
            fprintf(stderr, "can't resume the container; trying again\n");
            return 0;
        }
        bool stopped = state == CONTAINER_PAUSED
            || (state == CONTAINER_EXITED && work_state == WORK_KILLED);
        if (stopped || state == CONTAINER_ABSENT || state == CONTAINER_CREATED) {
            resuming = false;
            if (stopped && ++failed_resumes < 20) {
                fprintf(stderr, "can't resume the container; trying again\n");
                return 0;
            }
            failed_resumes = 0;
            return retval;
        }
    }
    if (sent_stop && thaw_container()) {
        if (get_container_state(state) || is_up(state)) {
            fprintf(stderr, "can't resume the container; trying again\n");
            work_state = WORK_FROZEN;
            return 0;
        }
        // It's gone, which the main loop will see.
        sent_stop = false;
    }
    if (kill_tried && work_state != WORK_KILLED) remove(SUSPENDED_FILE);
    work_state = WORK_RUNNING;
    running = true;
    resuming = kill_tried = false;
    failed_resumes = 0;
    return 0;
}

'''

# The signal may have ended the Podman command too, so its failure says nothing about the task.
EXIT_IF_SIGNALED = '''#ifndef _WIN32
                if (pause_and_exit) stop_work_and_exit();
#endif
'''

# An earlier wrapper may have left a container that works. While Podman can't tell, do what the client
# says as if there were one, and don't end the task.
FIRST_LOOK = '''    int state;
    docker_ready = true;
    for (int i=0; (retval = get_container_state(state)); i++) {
        if (i == 300) {
            fprintf(stderr, "get_container_state() failed: %d\\n", retval);
            cleanup();
            boinc_finish(1);
        }
        running = true;
#ifndef _WIN32
        if (pause_and_exit) stop_work_and_exit();
#endif
        poll_client_msgs();
        boinc_sleep(1);
    }
    work_state = WORK_RUNNING;
    stop_pending = resuming = kill_tried = false;
    running = state != CONTAINER_ABSENT;
#ifndef _WIN32
    if (pause_and_exit) stop_work_and_exit();
#endif
    running = false;
'''

# Before the container is started or resumed. Building the image can take minutes, and the client
# doesn't stop the wrapper for a suspend. From here on a signal has to stop the container again.
WAIT_FOR_CLIENT = '''    nothing_started = false;
    while (1) {
        // the client's first messages take a moment to arrive
        boinc_sleep(POLL_PERIOD);
#ifndef _WIN32
        if (pause_and_exit) stop_work_and_exit();
#endif
        retval = poll_client_msgs();
        if (retval) {
            if (work_state == WORK_PAUSED) {
                fprintf(stderr, "unpause failed; killing\\n");
                retval = kill_container();
                if (retval && !replace_dead_container()) {
                    fprintf(stderr, "kill also failed - quitting\\n");
                    cleanup();
                    boinc_finish(1);
                }
            }
            work_state = WORK_RUNNING;
            resuming = false;
            need_start = true;
            continue;
        }
        BOINC_STATUS status;
        boinc_get_status(&status);
        if (running && !stop_pending && !status.suspended) break;
    }
'''

CHECKED_COMMAND = '''// Run a Podman command. DOCKER_CONN::command() returns 0 also when the command failed: on Windows it
// doesn't ask, and on a Mac BOINC's Run_Podman always reports success. So let the shell that runs
// the command confirm that it worked.
//
static int checked_command(const char *cmd, vector<string> &out, bool verbose) {
    const char *done = "usnm_command_done";
    const char *then = "&&";
#ifdef __APPLE__
    // Run_Podman runs its arguments in a second shell, which gets the && if this one doesn't use it
    if (docker_type == PODMAN) then = "'&&'";
#endif
    string checked = string(cmd) + " 2>&1 " + then + " echo " + done;
    int retval = docker_conn.command(checked.c_str(), out, verbose);
    if (retval) return retval;
    return output_has_str(out, done) ? 0 : -1;
}

'''

REPLACEMENTS = (
    ('// check for commands from the client\n//\nint poll_client_msgs() {\n',
     FUNCTIONS + '// check for commands from the client\n//\nint poll_client_msgs() {\n'),
    ('no heartbeat from client - pausing and exiting\\n");\n        container_op("pause");\n        exit(0);\n',
     'no heartbeat from client - pausing and exiting\\n");\n        stop_work_and_exit();\n'),
    ('got quit request from client - pausing container\\n");\n        container_op("pause");\n        exit(0);\n',
     'got quit request from client - pausing container\\n");\n        stop_work_and_exit();\n'),
    ('        if (running) {\n            retval = container_op("pause");\n            if (retval) return retval;\n'
     '            running = false;\n        }\n',
     '        // If we exited here, nothing would stop the container. Try again soon.\n'
     '        if (stop_work()) {\n'
     '            fprintf(stderr, "can\'t stop the container; trying again\\n");\n'
     '            boinc_sleep(5);\n'
     '        }\n'),
    # Podman before 4 refuses to kill a paused container, and then rm without --force leaves it.
    # A task that ends must leave no container, whether that works or not.
    ('// Clean up at end of job.\n',
     '// Podman can be asked about the container\n//\nstatic bool docker_ready = false;\n\n// Clean up at end of job.\n'),
    ('    snprintf(cmd, sizeof(cmd), "container rm %s", container_name);\n'
     '    docker_conn.command(cmd, out, verbose_std());\n',
     '    snprintf(cmd, sizeof(cmd), "container rm --force %s", container_name);\n'
     '    docker_conn.command(cmd, out, verbose_std());\n'
     '    for (int i=0; docker_ready && i<60; i++) {\n'
     '        int state;\n'
     '        if (!get_container_state(state) && state == CONTAINER_ABSENT) break;\n'
     '        fprintf(stderr, "can\'t remove the container; trying again\\n");\n'
     '        boinc_sleep(5);\n'
     '        docker_conn.command(cmd, out, verbose_std());\n'
     '    }\n'),
    ('        if (!running) {\n            retval = container_op("unpause");\n            if (retval) return retval;\n'
     '            running = true;\n',
     '        if (!running || stop_pending) {\n            retval = resume_work();\n'
     '            if (retval) return retval;\n'),
    ('            if (running) {\n                container_op("pause");\n            }\n            exit(0);\n',
     '            stop_work_and_exit();\n'),
    ('            // don\'t fail job; wrapper restart might fix things\n            exit(0);\n',
     '            // don\'t fail job; wrapper restart might fix things\n            stop_work_and_exit();\n'),
    # A container killed for a suspend has exited, but the job hasn't finished. And while the wrapper
    # can't stop or resume the work, a failed look at the container must not end the task.
    ('        if (i%STATUS_PERIOD == 0) {\n',
     '        if (i%STATUS_PERIOD == 0 && work_state != WORK_KILLED && !stop_pending && !resuming) {\n'),
    ('        // already running; do nothing\n', '        running = true;\n'),
    ('        fprintf(stderr, "container is paused; unpausing\\n");\n        retval = container_op("unpause");\n'
     '        if (retval) {\n            fprintf(stderr, "unpause failed; killing\\n");\n'
     '            retval = container_op("kill");\n            if (retval) {\n'
     '                fprintf(stderr, "kill also failed - quitting\\n");\n                cleanup();\n'
     '                boinc_finish(1);\n            }\n            need_start = true;\n        }\n',
     '        fprintf(stderr, "container is paused\\n");\n        work_state = WORK_PAUSED;\n'
     '        sent_stop = container_frozen();\n'),
    # A wrapper that quit while the container was frozen left it that way. One that was killed while it
    # stopped the processes may not have got to all.
    ('        fprintf(stderr, "container is in other state; restarting\\n");\n        container_op("kill");\n',
     '        if (container_frozen() && !freeze_container()) {\n'
     '            fprintf(stderr, "the container\'s processes are stopped\\n");\n'
     '            work_state = WORK_FROZEN;\n'
     '            break;\n'
     '        }\n'
     '#ifndef _WIN32\n'
     '        if (pause_and_exit) {\n'
     '            running = true;\n'
     '            stop_work_and_exit();\n'
     '        }\n'
     '#endif\n'
     '        fprintf(stderr, "container is in other state; restarting\\n");\n'
     '        if (kill_container()) {\n'
     '            running = !replace_dead_container();\n'
     '        }\n'),
    ('    if (need_start) {\n', WAIT_FOR_CLIENT + '    if (need_start) {\n'),
    ('    int state;\n    retval = get_container_state(state);\n    if (retval) {\n'
     '        fprintf(stderr, "get_container_state() failed: %d\\n", retval);\n        boinc_finish(1);\n    }\n',
     FIRST_LOOK),
    # From the start, as there may be a container to stop. But there's none while the image is built.
    ('    // don\'t write to stderr before this; it won\'t go to stderr.txt\n',
     '    // don\'t write to stderr before this; it won\'t go to stderr.txt\n'
     '#ifndef _WIN32\n    init_signal_handler();\n#endif\n'),
    ('    pause_and_exit = true;\n', '    if (nothing_started) _exit(0);\n    pause_and_exit = true;\n'),
    ('"creating container %s\\n", container_name);\n        }\n',
     '"creating container %s\\n", container_name);\n        }\n        nothing_started = true;\n'
     '#ifndef _WIN32\n        if (pause_and_exit) exit(0);\n#endif\n'),
    # On Windows and a Mac a failed look seemed to show that there is no container, and a failed pause that it worked.
    ('int get_container_state(int &state) {\n', CHECKED_COMMAND + 'int get_container_state(int &state) {\n'),
    ('    retval = docker_conn.command(cmd, out, verbose_all());\n    if (retval) return retval;\n    for (string line: out) {\n'
     '        char buf[1024];\n',
     '    retval = checked_command(cmd, out, verbose_all());\n    if (retval) return retval;\n    for (string line: out) {\n'
     '        char buf[1024];\n'),
    ('"%s %s", op, container_name);\n    int retval = docker_conn.command(',
     '"%s %s", op, container_name);\n    int retval = checked_command('),
    # One failed look at the container ended the task and lost its work.
    ('    retval = docker_conn.command(cmd, out, verbose_all());\n    if (retval) return JOB_FAIL;\n',
     '    // Podman may only be busy. This is called every 10 s, so ask for about 5 minutes.\n'
     '    static int failed_looks = 0;\n'
     '    retval = checked_command(cmd, out, verbose_all());\n'
     '    if (retval) return ++failed_looks < 30 ? JOB_IN_PROGRESS : JOB_FAIL;\n'
     '    failed_looks = 0;\n'),
    # A signal while the wrapper waited for Podman made the command look failed, and so the task.
    ('    sa.sa_flags = 0;\n', '    sa.sa_flags = SA_RESTART;\n'),
    ('            switch(poll_app()) {\n            case JOB_FAIL:\n',
     '            switch(poll_app()) {\n            case JOB_FAIL:\n' + EXIT_IF_SIGNALED),
    ('            fprintf(stderr, "start failed: %d\\n", retval);\n',
     EXIT_IF_SIGNALED + '            fprintf(stderr, "start failed: %d\\n", retval);\n'),
)

INCLUDES = '#ifndef _WIN32\n#include <unistd.h>\n#endif\n#ifdef __linux__\n#include <cerrno>\n#include <csignal>\n#include <ctime>\n#include <dirent.h>\n#include <utility>\n#endif\n'


def patch_source(text: str) -> str:
    if "stop_work" in text:
        raise ValueError("the suspend patch is already applied")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected exactly 1 occurrence in docker_wrapper.cpp, found {count}: {old.strip()}")
        text = text.replace(old, new, 1)
    if left := [op for op in ("pause", "unpause") if text.count(f'container_op("{op}")') != 1]:
        raise ValueError(f"docker_wrapper.cpp has an unexpected number of these container operations: {left}")
    first = text.index("#include")
    return text[:first] + INCLUDES + text[first:]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True)
    source = parser.parse_args().source
    source.write_text(patch_source(source.read_text()))


if __name__ == "__main__":
    main()
