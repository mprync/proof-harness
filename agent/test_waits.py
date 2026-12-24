"""Every kind of wait in the C library ends early, so what follows it half an hour later is found."""
import json
import os
import shutil
import subprocess
import sys
import unittest

from .test_late import FAULTS
from .test_outside import Outside

CC = shutil.which("cc")
LINUX = sys.platform == "linux"
# The program answers a payment, writes it to a file and starts one wait. Its name is the first argument.
SERVER = r"""
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <semaphore.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/epoll.h>
#include <sys/timerfd.h>
#else
#include <dispatch/dispatch.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <servers/bootstrap.h>
#include <sys/event.h>
#endif
#define LATE 1800
static const char *program, *kind, *folder;
static void save(const char *text) {
  char path[4096] = {0};
  strcat(strcat(path, folder), "/paid.txt");
  int out = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
  if (write(out, text, strlen(text)) < 0) abort();
  close(out);
}
static void ring(int number) { (void)number; save("late"); }
static void need(int right) { if (!right) { perror(kind); _exit(9); } }
static struct timespec at(clockid_t clock) {
  struct timespec now;
  clock_gettime(clock, &now);
  now.tv_sec += LATE;
  return now;
}
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER, held = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cond = PTHREAD_COND_INITIALIZER;
static int is(const char *name) { return !strcmp(kind, name); }
#ifdef __APPLE__
typedef struct { mach_msg_header_t head; char room[256]; } Message;
static int hears(mach_port_t from) {
  Message answer;
  return mach_msg(&answer.head, MACH_RCV_MSG, 0, sizeof answer, from, 0, 0) == 0;
}
/* Ask the service of the test. The answer comes to the port that this gives back. */
static mach_port_t asks(void) {
  mach_port_t service, own;
  need(!bootstrap_look_up(bootstrap_port, getenv("SERVICE"), &service));
  need(!mach_port_allocate(mach_task_self(), MACH_PORT_RIGHT_RECEIVE, &own));
  mach_msg_header_t question = {MACH_MSGH_BITS(MACH_MSG_TYPE_COPY_SEND, MACH_MSG_TYPE_MAKE_SEND_ONCE), sizeof question, service, own, 0, 7};
  need(!mach_msg(&question, MACH_SEND_MSG, sizeof question, 0, 0, 0, 0));
  return own;
}
#endif
/* Waits so shortly, again and again, that the kernel often ends a wait just when its turn has come. */
static void *hurries(void *own) {
  unsigned seed = (unsigned)(size_t)own;
  for (;;) {
    struct timespec span = {0, 100000 + rand_r(&seed) % 900000};
    nanosleep(&span, 0);
  }
}
/* True when the time was up. False for what fires by itself later. */
static int waits(void) {
  struct timespec span = {LATE, 0}, end = at(CLOCK_REALTIME);
  struct timeval limit = {LATE, 0};
  struct itimerval timer = {{0, 0}, {LATE, 0}};
  int two[2];
  need(!pipe(two));
  struct pollfd file = {two[0], POLLIN, 0};
  fd_set set;
  FD_ZERO(&set);
  FD_SET(two[0], &set);
  signal(SIGALRM, ring);
  if (is("sleep")) return sleep(LATE) == 0;
  if (is("usleep")) return usleep(LATE * 1000000u) == 0;
  if (is("nanosleep")) return nanosleep(&span, 0) == 0;
  if (is("poll")) return poll(&file, 1, LATE * 1000) == 0;
  if (is("select")) return select(two[0] + 1, &set, 0, 0, &limit) == 0 && !FD_ISSET(two[0], &set);
  if (is("pselect")) return pselect(two[0] + 1, &set, 0, 0, &span, 0) == 0 && !FD_ISSET(two[0], &set);
  if (is("cond")) { pthread_mutex_lock(&mutex); return pthread_cond_timedwait(&cond, &mutex, &end) == ETIMEDOUT; }
  if (is("receive")) {
    char byte;
    need(!socketpair(AF_UNIX, SOCK_STREAM, 0, two) && !setsockopt(two[0], SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof limit));
    return recv(two[0], &byte, 1, 0) == -1 && errno == EAGAIN;
  }
  if (is("alarm")) { alarm(LATE); return 0; }
  if (is("hurry") || is("hurry and pay")) {
    pthread_t threads[4];
    for (size_t i = 0; i < 4; i++) need(!pthread_create(&threads[i], 0, hurries, (void *)(i + 1)));
    sleep(8);
    return is("hurry and pay");
  }
  if (is("setitimer")) { need(!setitimer(ITIMER_REAL, &timer, 0)); return 0; }
  if (is("fork")) {
    pid_t child = fork();
    if (!child) { sleep(LATE); save("late"); _exit(0); }
    waitpid(child, 0, 0);
    return 0;
  }
  if (is("exec")) {
    pid_t child = fork();
    if (!child) { execl(program, program, "alone", folder, (char *)0); _exit(9); }
    waitpid(child, 0, 0);
    return 0;
  }
#ifdef __linux__
  struct itimerspec once = {{0, 0}, {LATE, 0}};
  unsigned long long times = 0;
  if (is("clock_nanosleep")) return clock_nanosleep(CLOCK_MONOTONIC, 0, &span, 0) == 0;
  if (is("until")) { end = at(CLOCK_MONOTONIC); return clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &end, 0) == 0; }
  if (is("ppoll")) return ppoll(&file, 1, &span, 0) == 0;
  if (is("semaphore")) { sem_t sem; sem_init(&sem, 0, 0); return sem_timedwait(&sem, &end) == -1 && errno == ETIMEDOUT; }
  if (is("mutex")) return pthread_mutex_timedlock(&held, &end) == ETIMEDOUT;
  if (is("epoll")) { struct epoll_event event; return epoll_wait(epoll_create1(0), &event, 1, LATE * 1000) == 0; }
  if (is("timerfd") || is("timerfd in epoll")) {
    int clock = timerfd_create(CLOCK_MONOTONIC, 0);
    need(!timerfd_settime(clock, 0, &once, 0));
    if (is("timerfd in epoll")) {
      struct epoll_event event = {.events = EPOLLIN};
      int all = epoll_create1(0);
      need(!epoll_ctl(all, EPOLL_CTL_ADD, clock, &event));
      need(epoll_wait(all, &event, 1, -1) == 1);
    }
    return read(clock, &times, 8) == 8 && times == 1;
  }
  if (is("timer_create")) {
    timer_t made;
    struct sigevent event = {.sigev_notify = SIGEV_SIGNAL, .sigev_signo = SIGALRM};
    need(!timer_create(CLOCK_MONOTONIC, &event, &made) && !timer_settime(made, 0, &once, 0));
    return 0;
  }
  if (is("sigtimedwait")) {
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGUSR1);
    pthread_sigmask(SIG_BLOCK, &signals, 0);
    return sigtimedwait(&signals, 0, &span) == -1 && errno == EAGAIN;
  }
#else
  struct kevent event;
  if (is("kevent")) return kevent(kqueue(), 0, 0, &event, 1, &span) == 0;
  if (is("timer in kevent")) {
    EV_SET(&event, 1, EVFILT_TIMER, EV_ADD | EV_ONESHOT, NOTE_SECONDS, LATE, 0);
    return kevent(kqueue(), &event, 1, &event, 1, 0) == 1;
  }
  if (is("mach_wait_until")) {
    mach_timebase_info_data_t base;
    mach_timebase_info(&base);
    return mach_wait_until(mach_absolute_time() + LATE * 1000000000ull * base.denom / base.numer) == 0;
  }
  if (is("dispatch semaphore"))
    return dispatch_semaphore_wait(dispatch_semaphore_create(0), dispatch_time(DISPATCH_TIME_NOW, LATE * NSEC_PER_SEC)) != 0;
  if (is("dispatch after")) {
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, LATE * NSEC_PER_SEC), dispatch_get_global_queue(0, 0), ^{ save("late"); });
    return 0;
  }
  if (is("answer in a queue")) {
    mach_port_t own = asks();
    dispatch_source_t source = dispatch_source_create(DISPATCH_SOURCE_TYPE_MACH_RECV, own, 0, dispatch_get_global_queue(0, 0));
    dispatch_source_set_event_handler(source, ^{ if (hears(own)) save("late"); });
    dispatch_resume(source);
    return 0;
  }
  if (is("answer in a port set")) {
    mach_port_t own = asks(), all;
    need(!mach_port_allocate(mach_task_self(), MACH_PORT_RIGHT_PORT_SET, &all) && !mach_port_insert_member(mach_task_self(), own, all));
    return hears(all);
  }
  if (is("answered")) return !hears(asks());
#endif
  need(is("nothing"));
  return 0;
}
static void *late(void *none) {
  if (waits()) save("late");
  return none;
}
// Nobody ever opens the other end.
static void *listens(void *path) { open(path, O_RDONLY); return path; }
int main(int count, char **args) {
  need(count == 3);
  program = args[0], kind = args[1], folder = args[2];
  if (is("alone")) { sleep(LATE); save("late"); return 0; }
  pthread_mutex_lock(&held);
  static char pipe[4096];
  pthread_t listener;
  snprintf(pipe, sizeof pipe, "%s/pipe", folder);
  need(!mkfifo(pipe, 0600) && !pthread_create(&listener, 0, listens, pipe));
  struct sockaddr_in place = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
  socklen_t size = sizeof place;
  int server = socket(AF_INET, SOCK_STREAM, 0);
  need(!bind(server, (struct sockaddr *)&place, size) && !listen(server, 9) && !getsockname(server, (struct sockaddr *)&place, &size));
  printf("http://127.0.0.1:%d\n", ntohs(place.sin_port));
  fflush(stdout);
  for (;;) {
    char text[4096] = {0};
    size_t have = 0;
    int peer = accept(server, 0, 0);
    if (peer < 0) continue;
    const char *body = 0;
    while ((!(body = strstr(text, "\r\n\r\n")) || !body[4]) && have < sizeof text - 1) {
      ssize_t more = read(peer, text + have, sizeof text - 1 - have);
      if (more <= 0) break;
      have += more;
    }
    pthread_t thread;
    save("1");
    need(!pthread_create(&thread, 0, late, 0) && !pthread_detach(thread));
    const char *reply = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
    need(write(peer, reply, strlen(reply)) > 0);
    close(peer);
  }
}
"""
KINDS = ["sleep", "usleep", "nanosleep", "poll", "select", "pselect", "cond", "receive", "alarm", "setitimer", "fork", "exec",
         *(["clock_nanosleep", "until", "ppoll", "semaphore", "mutex", "epoll", "timerfd", "timerfd in epoll", "timer_create",
            "sigtimedwait"] if LINUX else
           ["kevent", "timer in kevent", "mach_wait_until", "dispatch semaphore", "dispatch after"])]
# A service of the system, which has a clock of its own. It answers after so many seconds, or never.
SERVICE = r"""
#include <mach/mach.h>
#include <servers/bootstrap.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
int main(int count, char **args) {
  struct { mach_msg_header_t head; char room[256]; } question;
  mach_port_t own;
  mach_port_allocate(mach_task_self(), MACH_PORT_RIGHT_RECEIVE, &own);
  mach_port_insert_right(mach_task_self(), own, own, MACH_MSG_TYPE_MAKE_SEND);
  puts(count == 3 && !bootstrap_register(bootstrap_port, args[1], own) ? "ready" : "refused");
  fflush(stdout);
  while (!mach_msg(&question.head, MACH_RCV_MSG, 0, sizeof question, own, 0, 0)) {
    if (atoi(args[2]) < 0) continue;
    sleep(atoi(args[2]));
    mach_msg_header_t answer = {MACH_MSGH_BITS(MACH_MSG_TYPE_MOVE_SEND_ONCE, 0), sizeof answer, question.head.msgh_remote_port, 0, 0, 8};
    mach_msg(&answer, MACH_SEND_MSG, sizeof answer, 0, 0, 0, 0);
  }
  return 1;
}
"""

# Switches an oven off after half an hour. FAULT ends the program so many seconds after that.
OVEN = r"""
#include <arpa/inet.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static volatile int hot;

static void *off(void *nothing) {
    sleep(1800);
    hot = 0;
    if (getenv("FAULT")) {
        sleep(atoi(getenv("FAULT")));
        _exit(3);
    }
    return nothing;
}

int main(void) {
    struct sockaddr_in here = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    socklen_t size = sizeof here;
    int door = socket(AF_INET, SOCK_STREAM, 0);
    if (bind(door, (void *)&here, size) || listen(door, 16) || getsockname(door, (void *)&here, &size)) return 1;
    printf("http://127.0.0.1:%d\n", ntohs(here.sin_port));
    fflush(stdout);
    for (;;) {
        char text[4096] = "", day[16], body[64];
        int call = accept(door, 0, 0);
        /* A request without a body ends with an empty line. */
        for (size_t had = 0; !strstr(text, "\r\n\r\n");) {
            ssize_t got = read(call, text + had, sizeof text - had - 1);
            if (got <= 0) break;
            had += got;
        }
        if (!strncmp(text, "POST", 4)) {
            pthread_t timer;
            hot = 1;
            pthread_create(&timer, 0, off, 0);
            pthread_detach(timer);
        }
        time_t now = time(0);
        strftime(day, sizeof day, "%Y-%m-%d", gmtime(&now));
        int length = snprintf(body, sizeof body, "{\"day\": \"%s\", \"hot\": %s}", day, hot ? "true" : "false");
        dprintf(call, "HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", length, body);
        close(call);
    }
}
"""
OFF = """flow oven
in day    "2028-02-29" "2028-12-30"
in passed 1798..1801

out today       = day
out before bool = true
out after  bool = passed < 1800
"""


@unittest.skipUnless(CC, "requires a C compiler")
class Waits(Outside):
    def plan(self, *flags, late=None, **env):
        """The project for one kind of wait."""
        (self.root / "pay.c").write_text(SERVER)
        subprocess.run([CC, "-pthread", *flags, "-o", "pay", "pay.c"], cwd=self.root, check=True)
        self.rule.write_text('flow pay\nin amount 1..1\nout status = 200\nout paid = 1\n')
        steps = [{"http": "POST /pay", "json": "$0", "take": ["status"]}, {"file": "paid.txt", "take": [""]}]
        (self.root / "steps.json").write_text(json.dumps(dict(steps=steps, env=env, **({"late": late} if late else {}))))
        return lambda kind: self.project(dict(worker=[str(self.root / "pay"), kind, "{dir}"], scenario="steps.json"))

    def check(self, *flags):
        plan = self.plan(*flags)
        self.assertNotIn("notes", self.prove(plan("nothing")))
        for kind in KINDS:
            with self.subTest(kind):
                self.assertRegex(self.said(plan(kind)), FAULTS["file"])

    def test_with_the_shared_c_library(self):
        self.check()

    @unittest.skipUnless(LINUX, "only Linux has static programs")
    def test_static(self):
        self.check("-static")

    @unittest.skipUnless(LINUX, "only Linux has a runner that takes a thread's calls over")
    def test_a_thread_that_wakes_by_itself_when_its_turn_comes(self):
        plan = self.plan(late=10)
        self.assertNotIn("notes", self.prove(plan("hurry")))
        self.assertRegex(self.said(plan("hurry and pay")), FAULTS["file"])

    def asks(self, seconds):
        """The plans of a program that asks a service of the system, which answers after so many seconds of real time."""
        (self.root / "service.c").write_text(SERVICE)
        subprocess.run([CC, "-w", "-o", "service", "service.c"], cwd=self.root, check=True)
        name = f"proof-harness.test.{os.getpid()}.{seconds}"
        service = subprocess.Popen([self.root / "service", name, str(seconds)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(service.communicate)
        self.addCleanup(service.kill)
        self.assertEqual(service.stdout.readline(), "ready\n")
        return self.plan("-w", SERVICE=name)

    @unittest.skipIf(LINUX, "only macOS has Mach messages")
    def test_the_hour_begins_only_after_a_service_of_the_system_has_answered(self):
        plan = self.asks(1)
        self.assertNotIn("notes", self.prove(plan("answered")))
        for kind in "answer in a queue", "answer in a port set":
            with self.subTest(kind):
                self.assertRegex(self.said(plan(kind)), FAULTS["file"])

    @unittest.skipIf(LINUX, "only macOS has Mach messages")
    def test_a_service_of_the_system_that_does_not_answer_is_named(self):
        result = self.prove(self.asks(-1)("answer in a queue"))
        self.assertEqual(result["coverage"], "sampled", result)
        self.assertIn("a service of the system has not answered", str(result["notes"]))


@unittest.skipUnless(CC, "requires a C compiler")
@unittest.skipUnless(LINUX, "only Linux has static programs")
class Static(Outside):
    """A program that loads no library has the clock of the case, and its timers fire when time passes."""

    def oven(self, now="", rest="", **env):
        source = OVEN.replace("now = time(0)", "now = time(0)" + now).replace("sleep(1800)", f"sleep(1800{rest})")
        (self.root / "oven.c").write_text(source)
        subprocess.run([CC, "-static", "-pthread", "-o", "oven", "oven.c"], cwd=self.root, check=True)
        self.rule.write_text(OFF)
        steps = [{"http": "POST /oven", "take": ["/day", "/hot"]}, {"clock": {"plus": "$1"}}, {"http": "GET /oven", "take": ["/hot"]}]
        (self.root / "steps.json").write_text(json.dumps(dict(clock=["$0", "T23:10:00Z"], env=env, steps=steps)))
        return self.project(dict(worker=[str(self.root / "oven")], scenario="steps.json"))

    def test_the_date_and_half_an_hour(self):
        self.assertNotIn("notes", self.prove(self.oven()))

    def test_an_hour_ahead(self):
        self.assertIn("today", json.dumps(self.prove(self.oven(now=" + 3600"), "fail")))

    def test_a_second_too_late(self):
        self.assertIn("after", json.dumps(self.prove(self.oven(rest=" + 1"), "fail")))

    def test_a_crash_after_half_an_hour_more(self):
        self.assertIn("the application stopped", self.said(self.oven(FAULT="1800")))


if __name__ == "__main__":
    unittest.main()
