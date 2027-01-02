#!/usr/bin/env python3
"""Let docker_wrapper read a container's CPU time and memory from its processes on Linux.

The stock wrapper asks `podman stats`. Without a systemd user session, as in the packaged Linux
BOINC service, a container has no cgroup of its own, and Podman then gives the use of the whole
service: all tasks together since the client started. Podman 3.4 and 4.9 also drop the exponent of a
very small or very large percentage, so 1.8e-06 reads as 1.8%. The wrapper passed such figures on, or
took them for an error and made up one busy CPU and 100 MB for each CPU of the task.

The BOINC client acts on both. It takes CPU time that no task reports for other programs' use, and
suspends computing when that passes the volunteer's limit. It also stops tasks when the memory they
report doesn't fit the volunteer's limit.

With this patch the wrapper adds up the CPU time and memory of the container's processes in /proc.
Where it has never been able to see them, as when Podman is a client of another machine, it assumes
one busy CPU for each CPU of the task, as before. Docker gives each container a cgroup, so its figures
are still used.

The wrapper now reports every second. It used to report every 10 seconds, and the client looks every
10 seconds too. When a report came just after a look, the client took 10 seconds of that task for other
programs' use: a quarter of a computer with 4 CPUs, which is also the client's default limit.

Applied to the Linux build (boinc/images/base/Containerfile) after patch-wrapper-suspend.py, whose
functions it uses. On Windows and a Mac, containers run in a virtual machine, and this doesn't apply.
"""
import argparse
from pathlib import Path

NEEDS = "static int process_tree(int root, vector<int> &tree) {"

FUNCTION = r'''#ifdef __linux__
#include <ctime>

struct PROC_USAGE {
    unsigned long long ticks;    // CPU time, with that of children that have ended
    unsigned long long started;  // since the computer started
    double rss;
};

// Return nonzero if the process is gone or can't be read.
//
static int read_usage(const char *pid, PROC_USAGE &u) {
    char path[64], buf[1024];
    snprintf(path, sizeof(path), "/proc/%s/stat", pid);
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    size_t n = fread(buf, 1, sizeof(buf)-1, f);
    fclose(f);
    buf[n] = 0;
    char *p = strrchr(buf, ')');
    unsigned long long user, kernel;
    long long child_user, child_kernel, pages;
    if (!p || sscanf(p+1, " %*c %*d %*d %*d %*d %*d %*u %*u %*u %*u %*u %llu %llu %lld %lld"
        " %*d %*d %*d %*d %llu %*u %lld",
        &user, &kernel, &child_user, &child_kernel, &u.started, &pages) != 6
    ) return -1;
    u.ticks = user + kernel + child_user + child_kernel;
    u.rss = (double)pages * sysconf(_SC_PAGESIZE);
    return 0;
}

// CPUs that the container is taken to use; negative if its use is measured
//
static double assumed_cpus = 0;
// CPU time reported on that assumption
//
static double assumed_seconds = 0;
// There is a figure for the container's memory
//
static bool have_usage = false;

// Get the CPU time that the container has used since the last call, and its memory.
// Return nonzero if its processes have never been found.
// Without `ask`, don't ask Podman where the container is.
//
static int container_usage(double &seconds, double &rss, bool ask) {
    static int root = 0;
    static unsigned long long root_started, counted;
    static double last_rss = 0;
    static bool found = false;
    char pid[32];
    PROC_USAGE u;

    snprintf(pid, sizeof(pid), "%d", root);
    if (!root || read_usage(pid, u) || u.started != root_started) {
        root = ask ? container_pid() : 0;
        snprintf(pid, sizeof(pid), "%d", root);
        if (root && read_usage(pid, u)) root = 0;
        if (root) {
            root_started = u.started;
            counted = 0;
        }
    }
    seconds = 0;
    rss = last_rss;
    // Once found, a container that can't be seen has ended, or Podman is busy. What it uses
    // meanwhile is in the next figure.
    if (!root) return found ? 0 : -1;

    vector<int> tree;
    process_tree(root, tree);
    unsigned long long ticks = 0;
    double sum = 0;
    for (int p: tree) {
        snprintf(pid, sizeof(pid), "%d", p);
        if (read_usage(pid, u)) continue;
        ticks += u.ticks;
        sum += u.rss;
    }
    if (!found) {
        // An earlier wrapper has reported what a container used that is older than this wrapper.
        // It reported every second until it stopped, so we leave out about a second. If it was killed, we
        // also leave out what the container used until now: too little does less harm than counting twice.
        // What this one has reported on an assumption counts too. The container may have been killed and
        // started again since, and what was reported before that start isn't its own.
        PROC_USAGE self;
        bool older = !read_usage("self", self) && root_started < self.started;
        long hz = sysconf(_SC_CLK_TCK);
        timespec now;
        clock_gettime(CLOCK_BOOTTIME, &now);
        double most = (now.tv_sec + now.tv_nsec/1e9 - (double)root_started/hz) * assumed_cpus;
        double reported = assumed_seconds < most ? assumed_seconds : most;
        counted = older ? ticks : reported > 0 ? reported * hz : 0;
        found = true;
    }
    // A process that ends while we read can be missed, or count twice. That is made up for next time.
    if (ticks > counted) {
        seconds = (double)(ticks - counted) / sysconf(_SC_CLK_TCK);
        counted = ticks;
    }
    if (sum > 0) last_rss = sum;
    rss = last_rss;
    return 0;
}
#endif

'''

REPLACEMENTS = (
    ('int main(int argc, char** argv) {\n', FUNCTION + 'int main(int argc, char** argv) {\n'),
    ('                retval = get_stats(ru);\n'
     '                if (retval) {\n',
     '                double seconds = -1;\n'
     '#ifdef __linux__\n'
     '                if (docker_type == PODMAN) {\n'
     '                    retval = container_usage(seconds, ru.wss, true);\n'
     '                    if (retval) print_once("can\'t see the container\'s processes; assuming it uses all its CPUs\\n");\n'
     '                } else\n'
     '#endif\n'
     '                retval = get_stats(ru);\n'
     '                if (retval) {\n'),
    ('                cpu_time += STATUS_PERIOD*ru.cpu_frac;\n',
     '#ifdef __linux__\n'
     '                assumed_cpus = (retval || seconds < 0) ? ru.cpu_frac : -1;\n'
     '                if (assumed_cpus >= 0) assumed_seconds += seconds = POLL_PERIOD*assumed_cpus;\n'
     '                cpu_time += seconds;\n'
     '                have_usage = true;\n'
     '#else\n'
     '                cpu_time += STATUS_PERIOD*ru.cpu_frac;\n'
     '#endif\n'),
    ('        if (i%STATUS_PERIOD == 0 && work_state != WORK_KILLED && !stop_pending && !resuming) {\n',
     '#ifdef __linux__\n'
     '        // The client compares this with the use of the whole computer, so keep it up to date\n'
     '        if (i%STATUS_PERIOD && have_usage && running && work_state != WORK_KILLED && !stop_pending && !resuming) {\n'
     '            double seconds;\n'
     '            if (assumed_cpus < 0) container_usage(seconds, ru.wss, false);\n'
     '            else assumed_seconds += seconds = POLL_PERIOD*assumed_cpus;\n'
     '            cpu_time += seconds;\n'
     '            boinc_report_app_status_aux(cpu_time, cpu_time, get_fraction_done(), 0, 0, 0, ru.wss);\n'
     '        }\n'
     '#endif\n'
     '        if (i%STATUS_PERIOD == 0 && work_state != WORK_KILLED && !stop_pending && !resuming) {\n'),
)


def patch_source(text: str) -> str:
    if "container_usage" in text:
        raise ValueError("the usage patch is already applied")
    if NEEDS not in text:
        raise ValueError("apply patch-wrapper-suspend.py first")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected exactly 1 occurrence in docker_wrapper.cpp, found {count}: {old.strip()}")
        text = text.replace(old, new, 1)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True)
    source = parser.parse_args().source
    source.write_text(patch_source(source.read_text()))


if __name__ == "__main__":
    main()
