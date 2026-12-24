//! Every server here is a few lines that do one thing wrong or right, so a measurement has a known answer.
use proof_harness_load::{run, Outcome, Plan, Text};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::{
        atomic::{AtomicUsize, Ordering::SeqCst},
        Arc, Mutex,
    },
    thread,
    time::Duration,
};

const OK: &str = "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok";

/// Answer each request on every connection. An answer of None closes the connection.
fn serve(answer: impl Fn(&str, &str) -> Option<String> + Send + Sync + 'static) -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let answer = Arc::new(answer);
    thread::spawn(move || {
        for stream in listener.incoming() {
            let answer = answer.clone();
            thread::spawn(move || talk(stream.unwrap(), &*answer));
        }
    });
    port
}

fn talk(mut stream: TcpStream, answer: &dyn Fn(&str, &str) -> Option<String>) {
    let mut reader = BufReader::new(stream.try_clone().unwrap());
    loop {
        let (mut head, mut size) = (String::new(), 0);
        loop {
            let mut line = String::new();
            if reader.read_line(&mut line).unwrap_or(0) == 0 {
                return;
            }
            if let Some(length) = line.strip_prefix("Content-Length: ") {
                size = length.trim().parse().unwrap();
            }
            if line == "\r\n" {
                break;
            }
            head += &line;
        }
        let mut body = vec![0; size];
        reader.read_exact(&mut body).unwrap();
        let Some(reply) = answer(&head, &String::from_utf8(body).unwrap()) else {
            return;
        };
        if stream.write_all(reply.as_bytes()).is_err() || reply.contains("Connection: close") {
            return;
        }
    }
}

fn text(pieces: &[&str]) -> Text {
    Text(
        pieces
            .iter()
            .map(|piece| piece.as_bytes().to_vec())
            .collect(),
    )
}

fn plan(port: u16) -> Plan {
    Plan {
        port,
        head: text(&["GET / HTTP/1.1\r\nHost: 127.0.0.1"]),
        body: None,
        users: 1,
        span: Duration::from_millis(200),
        rate: Some(100.0),
        within: Duration::from_millis(500),
        headers: Vec::new(),
        bodies: true,
        each: false,
    }
}

fn load(plan: Plan) -> Outcome {
    run(&plan).unwrap()
}

fn answered(raw: &'static str) -> Outcome {
    load(plan(serve(move |_, _| Some(raw.into()))))
}

/// The only reason why no request got an answer.
fn reason(outcome: &Outcome) -> &str {
    assert!(outcome.times.is_empty() && outcome.answers.is_empty());
    assert_eq!(outcome.failed.len(), 1, "{:?}", outcome.failed);
    outcome.failed.keys().next().unwrap()
}

#[test]
fn a_rate_sends_every_request_once_with_its_number() {
    let seen = Arc::new(Mutex::new(Vec::new()));
    let log = seen.clone();
    let port = serve(move |head, body| {
        let line = head.lines().next().unwrap();
        log.lock().unwrap().push(format!("{line} {body}"));
        Some(OK.into())
    });
    let outcome = load(Plan {
        head: text(&["POST /pay/", " HTTP/1.1\r\nHost: a"]),
        body: Some(text(&["{\"id\":", "}"])),
        users: 4,
        ..plan(port)
    });
    assert_eq!(outcome.times.len(), 20);
    assert_eq!(
        (
            outcome.answers.len(),
            outcome.answers[0].count,
            outcome.answers[0].first
        ),
        (1, 20, 0)
    );
    assert_eq!(outcome.answers[0].shown.body, b"ok");
    let mut wanted: Vec<_> = (0..20)
        .map(|n| format!("POST /pay/{n} HTTP/1.1 {{\"id\":{n}}}"))
        .collect();
    wanted.sort();
    let mut seen = seen.lock().unwrap().clone();
    seen.sort();
    assert_eq!(seen, wanted);
}

#[test]
fn users_wait_for_their_own_answer_only() {
    let (now, most) = (Arc::new(AtomicUsize::new(0)), Arc::new(AtomicUsize::new(0)));
    let (open, peak) = (now.clone(), most.clone());
    let port = serve(move |_, _| {
        peak.fetch_max(open.fetch_add(1, SeqCst) + 1, SeqCst);
        thread::sleep(Duration::from_millis(20));
        open.fetch_sub(1, SeqCst);
        Some(OK.into())
    });
    let outcome = load(Plan {
        rate: None,
        users: 5,
        ..plan(port)
    });
    assert_eq!(most.load(SeqCst), 5);
    assert!(
        (15..=50).contains(&outcome.times.len()),
        "{}",
        outcome.times.len()
    );
    assert!(outcome.times[0] >= 20_000_000 && outcome.elapsed >= Duration::from_millis(180));
}

#[test]
fn a_rate_counts_the_wait_behind_a_slow_answer() {
    // One answer takes 400 ms. Everything that was due meanwhile was late as well, whoever was to blame.
    let slow = || {
        let sent = AtomicUsize::new(0);
        serve(move |_, _| {
            if sent.fetch_add(1, SeqCst) == 5 {
                thread::sleep(Duration::from_millis(400));
            }
            Some(OK.into())
        })
    };
    let late = |outcome: &Outcome| outcome.times.iter().filter(|&&ns| ns > 50_000_000).count();
    let span = Duration::from_millis(600);
    let within = Duration::from_secs(5);
    let open = load(Plan {
        span,
        within,
        ..plan(slow())
    });
    assert_eq!(open.times.len(), 60);
    assert!(late(&open) >= 30, "{}", late(&open));
    let closed = load(Plan {
        span,
        within,
        rate: None,
        ..plan(slow())
    });
    assert_eq!(late(&closed), 1);
}

#[test]
fn a_request_that_nobody_was_free_to_send_failed() {
    let port = serve(|_, _| {
        thread::sleep(Duration::from_millis(100));
        Some(OK.into())
    });
    let outcome = load(Plan {
        within: Duration::from_millis(150),
        ..plan(port)
    });
    assert_eq!(
        outcome.failed.keys().collect::<Vec<_>>(),
        ["no whole answer in time"]
    );
    let failed: u64 = outcome.failed.values().map(|(count, _)| count).sum();
    assert!(
        failed >= 15 && failed + outcome.times.len() as u64 == 20,
        "{failed}"
    );
    assert!(outcome.elapsed < Duration::from_millis(400));
}

#[test]
fn every_form_of_a_whole_answer_is_read() {
    for raw in [
        "HTTP/1.1 200 OK\r\ncontent-length:2\r\n\r\nok",
        "HTTP/1.0 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok",
        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;x=y\r\no\r\n1\r\nk\r\n0\r\nTrailer: 1\r\n\r\n",
        "HTTP/1.0 200\r\nConnection: close\r\n\r\nok",
        "HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
    ] {
        let outcome = answered(raw);
        assert_eq!(outcome.times.len(), 20, "{raw} {:?}", outcome.failed);
        assert_eq!((outcome.answers.len(), &outcome.answers[0].shown.body[..]), (1, &b"ok"[..]), "{raw}");
    }
    let empty = answered("HTTP/1.1 204 No Content\r\n\r\n");
    assert_eq!(
        (empty.times.len(), empty.answers[0].shown.status),
        (20, 204)
    );
    let port = serve(|_, _| Some("HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n".into()));
    let head = load(Plan {
        head: text(&["HEAD / HTTP/1.1\r\nHost: a"]),
        ..plan(port)
    });
    assert_eq!(head.times.len(), 20);
}

#[test]
fn an_answer_that_is_not_whole_is_a_failure_with_a_reason() {
    for (raw, wanted) in [
        (
            "HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok",
            "closed the connection within its answer",
        ),
        (
            "HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nok",
            "wrote more than its answer",
        ),
        (
            "HTTP/1.1 200 OK\r\nContent-Length: +2\r\n\r\nok",
            "invalid content length",
        ),
        (
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\nok",
            "more than one content-length",
        ),
        (
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\nok",
            "ambiguous",
        ),
        (
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
            "invalid chunk size",
        ),
        (
            "HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nok",
            "no whole answer in time",
        ),
        ("HTTP/1.1 2OO OK\r\n\r\n", "without a status"),
        ("hello\r\n\r\n", "not HTTP/1"),
    ] {
        let outcome = answered(raw);
        assert!(
            reason(&outcome).contains(wanted),
            "{raw} {:?}",
            outcome.failed
        );
        assert_eq!(outcome.failed.values().next(), Some(&(20, 0)));
    }
    let closed = load(plan(serve(|_, _| None)));
    assert!(
        reason(&closed).contains("closed the connection without an answer"),
        "{:?}",
        closed.failed
    );
    let nobody = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    assert!(reason(&load(plan(nobody))).contains("refused the connection"));
}

#[test]
fn a_connection_that_the_application_ended_while_idle_is_opened_again() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let _ = stream.read(&mut [0; 1000]);
            let _ = stream.write_all(OK.as_bytes());
        }
    });
    let outcome = load(plan(port));
    assert_eq!(
        (outcome.times.len(), outcome.failed.len()),
        (20, 0),
        "{:?}",
        outcome.failed
    );
}

#[test]
fn what_arrives_after_an_answer_belongs_to_nobody() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    thread::spawn(move || {
        for stream in listener.incoming() {
            thread::spawn(move || {
                let mut stream = stream.unwrap();
                while stream.read(&mut [0; 1000]).is_ok_and(|size| size > 0) {
                    let _ = stream.write_all(OK.as_bytes());
                    thread::sleep(Duration::from_millis(1));
                    let _ = stream.write_all(b"oops");
                }
            });
        }
    });
    let mut failed = load(plan(port)).failed;
    assert!(failed
        .remove("the application wrote more than its answer")
        .is_some());
    // On a busy machine the bytes can also arrive after the next request.
    failed.remove("an answer that is not HTTP/1");
    assert!(failed.is_empty());
}

#[test]
fn a_wrong_answer_among_many_is_kept_with_its_request() {
    let port = serve(|head, _| {
        let wrong = head.starts_with("GET /7 ");
        let id = head.split(' ').nth(1).unwrap().to_owned();
        let body = if wrong { "no" } else { "ok" };
        Some(format!(
            "HTTP/1.1 200 OK\r\nX-Path: {id}\r\nDate: {id}\r\nContent-Length: 2\r\n\r\n{body}"
        ))
    });
    let numbered = || text(&["GET /", " HTTP/1.1\r\nHost: a"]);
    let outcome = load(Plan {
        head: numbered(),
        ..plan(port)
    });
    let counts: Vec<_> = outcome
        .answers
        .iter()
        .map(|a| (a.shown.body.clone(), a.count, a.first))
        .collect();
    assert_eq!(counts, [(b"ok".to_vec(), 19, 0), (b"no".to_vec(), 1, 7)]);
    let each = load(Plan {
        head: numbered(),
        each: true,
        bodies: false,
        headers: vec!["x-path".into()],
        ..plan(port)
    });
    assert_eq!(each.answers.len(), 20);
    for (n, answer) in each.answers.iter().enumerate() {
        assert_eq!((answer.first, answer.count), (n as u64, 1));
        assert_eq!(answer.shown.headers, [("x-path".into(), format!("/{n}"))]);
        assert!(answer.shown.body.is_empty());
    }
}
