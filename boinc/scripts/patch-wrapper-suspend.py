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
The wrapper no longer exits when none of this works: it reports that and keeps trying. A container
isn't started while the task is suspended, and a task that ends (an abort, say) always removes its
container, also one that is still running or paused.

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build (build-mac-wrapper.sh),
after the other patches. check_wrapper_suspend.py runs the built wrapper with a real Podman, in CI too.
"""
import argparse
from pathlib import Path

FUNCTIONS = r'''// How the container's work was stopped. "running" is false unless this is WORK_RUNNING.
//
enum { WORK_RUNNING, WORK_PAUSED, WORK_FROZEN, WORK_KILLED };
static int work_state = WORK_RUNNING;

// Set once a pause has failed and something else worked, so it isn't tried each time
//
static bool cannot_pause = false;

#ifdef __linux__
// Read a process's state letter, parent and name. False if it's gone.
//
static bool read_proc(int pid, char &state, int &ppid, string &name) {
    char path[64], buf[1024];
    snprintf(path, sizeof(path), "/proc/%d/stat", pid);
    FILE *f = fopen(path, "r");
    if (!f) return false;
    size_t n = fread(buf, 1, sizeof(buf)-1, f);
    fclose(f);
    buf[n] = 0;
    // the name is in parentheses, and can contain spaces and parentheses
    char *p = strchr(buf, '('), *q = strrchr(buf, ')');
    if (!p || !q || q < p) return false;
    name = string(p+1, q-p-1);
    return sscanf(q+1, " %c %d", &state, &ppid) == 2;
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
        if (!read_proc(pid, state, ppid, name) || ppid != conmon) return 0;
        if (!read_proc(conmon, state, x, name) || name != "conmon") return 0;
        return pid;
    }
    return 0;
}

// The given process and all its descendants, parents first
//
static vector<int> process_tree(int root) {
    vector<std::pair<int, int> > procs;
    vector<int> tree(1, root);
    DIR *d = opendir("/proc");
    if (!d) return tree;
    while (struct dirent *e = readdir(d)) {
        int pid = atoi(e->d_name), ppid;
        char state;
        string name;
        if (pid > 0 && read_proc(pid, state, ppid, name)) {
            procs.push_back(std::make_pair(pid, ppid));
        }
    }
    closedir(d);
    for (size_t i=0; i<tree.size(); i++) {
        for (const std::pair<int, int>& p: procs) {
            if (p.second == tree[i]) tree.push_back(p.first);
        }
    }
    return tree;
}

static void continue_processes(int root) {
    for (int pid: process_tree(root)) {
        kill(pid, SIGCONT);
    }
}

// Stop all the container's processes. Return 0 only if they have all stopped.
//
static int freeze_container() {
    int root = container_pid();
    if (!root) return -1;
    for (int i=0; i<50; i++) {
        bool all_stopped = true;
        for (int pid: process_tree(root)) {
            char state;
            int ppid;
            string name;
            if (!read_proc(pid, state, ppid, name)) continue;
            if (state == 'T' || state == 'Z' || state == 'X') continue;
            all_stopped = false;
            if (kill(pid, SIGSTOP) && errno != ESRCH) {
                fprintf(stderr, "can't stop process %d: %s\n", pid, strerror(errno));
                continue_processes(root);
                return -1;
            }
        }
        if (all_stopped) return 0;
        usleep(100000);
    }
    continue_processes(root);
    return -1;
}

// Let a container that freeze_container() stopped carry on.
// Return nonzero if there is no such container.
//
static int thaw_container() {
    char state;
    int ppid;
    string name;
    int root = container_pid();
    if (!root || !read_proc(root, state, ppid, name) || state != 'T') return -1;
    continue_processes(root);
    return 0;
}
#else
static int freeze_container() { return -1; }
static int thaw_container() { return -1; }
#endif

// Tell the worker that a kill was ours, so it isn't blamed on the page it was reading
// (WRAPPER_STOPPED_FILE in crates/usnm-boinc/src/memgate.rs)
//
static int kill_container() {
    FILE *f = fopen("usnm_wrapper_stopped", "w");
    if (f) fclose(f);
    return container_op("kill");
}

// Stop the container's work: pause it, or else freeze its processes, or else kill it.
//
static int stop_work() {
    if (!running) return 0;
    if (!cannot_pause && !container_op("pause")) {
        work_state = WORK_PAUSED;
        running = false;
        return 0;
    }
    if (!freeze_container()) {
        if (!cannot_pause) fprintf(stderr, "stopped the container's processes instead\n");
        work_state = WORK_FROZEN;
    } else {
        int state;
        if (!get_container_state(state) && state == CONTAINER_EXITED) {
            // It finished by itself. The main loop will see that.
            return 0;
        }
        int retval = kill_container();
        if (retval) return retval;
        fprintf(stderr, "killed the container; it will start again from its checkpoint\n");
        work_state = WORK_KILLED;
    }
    cannot_pause = true;
    running = false;
    return 0;
}

// The wrapper is about to exit, so nothing will try again later
//
static void stop_work_and_exit() {
    for (int i=0; i<3 && stop_work(); i++) {
        boinc_sleep(1);
    }
    exit(0);
}

// Undo stop_work()
//
static int resume_work() {
    int retval = 0;
    switch (work_state) {
    case WORK_PAUSED:
        retval = container_op("unpause");
        break;
    case WORK_FROZEN:
        // if this fails the container is gone, which the main loop will see
        thaw_container();
        break;
    case WORK_KILLED:
        retval = container_op("start");
        break;
    }
    if (retval) return retval;
    work_state = WORK_RUNNING;
    running = true;
    return 0;
}

'''

# The signal may have ended the Podman command too, so its failure says nothing about the task.
EXIT_IF_SIGNALED = '''#ifndef _WIN32
                if (pause_and_exit) stop_work_and_exit();
#endif
'''

REPLACEMENTS = (
    ('// check for commands from the client\n//\nint poll_client_msgs() {\n',
     FUNCTIONS + '// check for commands from the client\n//\nint poll_client_msgs() {\n'),
    ('no heartbeat from client - pausing and exiting\\n");\n        container_op("pause");\n        exit(0);\n',
     'no heartbeat from client - pausing and exiting\\n");\n        stop_work_and_exit();\n'),
    ('got quit request from client - pausing container\\n");\n        container_op("pause");\n        exit(0);\n',
     'got quit request from client - pausing container\\n");\n        stop_work_and_exit();\n'),
    ('            retval = container_op("pause");\n            if (retval) return retval;\n'
     '            running = false;\n',
     '            // If we exited here, nothing would stop the container. Try again soon.\n'
     '            if (stop_work()) {\n'
     '                fprintf(stderr, "can\'t stop the container; trying again\\n");\n'
     '                boinc_sleep(5);\n'
     '            }\n'),
    # Podman before 4 refuses to kill a paused container, and then rm without --force leaves it.
    ('"container rm %s", container_name);\n', '"container rm --force %s", container_name);\n'),
    ('            retval = container_op("unpause");\n            if (retval) return retval;\n'
     '            running = true;\n',
     '            retval = resume_work();\n            if (retval) return retval;\n'),
    ('            if (running) {\n                container_op("pause");\n            }\n            exit(0);\n',
     '            stop_work_and_exit();\n'),
    # A container killed for a suspend has exited, but the job hasn't finished.
    ('        if (i%STATUS_PERIOD == 0) {\n',
     '        if (i%STATUS_PERIOD == 0 && work_state != WORK_KILLED) {\n'),
    # A wrapper that quit while the container was frozen left it that way.
    ('        fprintf(stderr, "container is in other state; restarting\\n");\n        container_op("kill");\n',
     '        if (!thaw_container()) {\n'
     '            fprintf(stderr, "container was stopped; carrying on\\n");\n'
     '            break;\n'
     '        }\n'
     '        fprintf(stderr, "container is in other state; restarting\\n");\n        kill_container();\n'),
    # Building the image can take minutes, and the client doesn't stop the wrapper for a suspend.
    ('    if (need_start) {\n',
     '    if (need_start) {\n'
     '        while (poll_client_msgs(), !running) {\n'
     '            boinc_sleep(POLL_PERIOD);\n'
     '        }\n'
     '        // A signal from here on has to stop the container too.\n'
     '#ifndef _WIN32\n'
     '        init_signal_handler();\n'
     '#endif\n'),
    # A signal while the wrapper waited for Podman made the command look failed, and so the task.
    ('    sa.sa_flags = 0;\n', '    sa.sa_flags = SA_RESTART;\n'),
    ('            switch(poll_app()) {\n            case JOB_FAIL:\n',
     '            switch(poll_app()) {\n            case JOB_FAIL:\n' + EXIT_IF_SIGNALED),
    ('            fprintf(stderr, "start failed: %d\\n", retval);\n',
     EXIT_IF_SIGNALED + '            fprintf(stderr, "start failed: %d\\n", retval);\n'),
)

INCLUDES = '#ifdef __linux__\n#include <cerrno>\n#include <csignal>\n#include <dirent.h>\n#include <unistd.h>\n#include <utility>\n#endif\n'


def patch_source(text: str) -> str:
    if "stop_work" in text:
        raise ValueError("the suspend patch is already applied")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected exactly 1 occurrence in docker_wrapper.cpp, found {count}: {old.strip()}")
        text = text.replace(old, new, 1)
    if left := [op for op in ("pause", "unpause") if text.count(f'container_op("{op}")') != 1 + (op == "unpause")]:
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
