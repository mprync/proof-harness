//! One connection to the application on this machine. It is used again for as long as the application allows.
use crate::answer::Raw;
use std::{
    io::{self, ErrorKind, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream},
    time::{Duration, Instant},
};

const HEAD: usize = 64 << 10;
const BODY: usize = 64 << 20;

pub enum Fault {
    /// The application gave no whole answer.
    App(String),
    /// This machine could not send, which says nothing about the application.
    Machine(String),
}

fn app(reason: impl Into<String>) -> Fault {
    Fault::App(reason.into())
}

pub struct Client {
    address: SocketAddr,
    stream: Option<TcpStream>,
    /// Bytes read from the connection and how many of them are used.
    read: Vec<u8>,
    used: usize,
}

impl Client {
    pub fn new(port: u16) -> Self {
        Self {
            address: (Ipv4Addr::LOCALHOST, port).into(),
            stream: None,
            read: Vec::new(),
            used: 0,
        }
    }

    /// Send a request and read its whole answer before the limit.
    pub fn send(&mut self, request: &[u8], limit: Instant) -> Result<Raw, Fault> {
        let answer = self.exchange(request, limit);
        if answer.is_err() {
            self.stream = None;
        }
        answer
    }

    fn exchange(&mut self, request: &[u8], limit: Instant) -> Result<Raw, Fault> {
        // An application may end a connection that nobody uses. A person's browser then opens another.
        match self.stream.as_ref().map(idle) {
            Some(Idle::Written) => return Err(app(EXTRA)),
            Some(Idle::Ended) => self.stream = None,
            Some(Idle::Silent) | None => {}
        }
        self.read.clear();
        self.used = 0;
        let stream = match &mut self.stream {
            Some(stream) => stream,
            none => {
                let stream =
                    TcpStream::connect_timeout(&self.address, left(limit)?).map_err(fault)?;
                stream.set_nodelay(true).map_err(fault)?;
                none.insert(stream)
            }
        };
        stream
            .set_write_timeout(Some(left(limit)?))
            .map_err(fault)?;
        // An application may answer and close before it has read everything, so its answer counts first.
        let written = stream.write_all(request);
        let head_only = request.starts_with(b"HEAD ");
        match self.answer(head_only, limit) {
            Err(Fault::App(reason)) => Err(written.err().map_or(Fault::App(reason), fault)),
            Ok(answer) => {
                if written.is_err() {
                    self.stream = None;
                }
                Ok(answer)
            }
            other => other,
        }
    }

    fn answer(&mut self, head_only: bool, limit: Instant) -> Result<Raw, Fault> {
        let (version, status, headers) = loop {
            let head = self.head(limit)?;
            // Other 1xx answers only announce the real one.
            if head.1 == 101 || !(100..200).contains(&head.1) {
                break head;
            }
        };
        let one = |name: &str| -> Result<Option<String>, Fault> {
            let mut found = headers
                .iter()
                .filter(|(key, _)| key == name)
                .map(|(_, value)| value);
            let first = found.next().map(|value| value.to_ascii_lowercase());
            match found.next() {
                None => Ok(first),
                Some(_) => Err(app(format!("more than one {name} header"))),
            }
        };
        let (length, coding) = (one("content-length")?, one("transfer-encoding")?);
        let connection = one("connection")?.unwrap_or_default();
        let has = |word: &str| connection.split(',').any(|part| part.trim() == word);
        let mut keep = !has("close") && (version == 1 || has("keep-alive"));
        let mut body = Vec::new();
        if head_only || matches!(status, 101 | 204 | 304) {
            keep &= status != 101;
        } else if let Some(coding) = coding {
            if coding != "chunked" || length.is_some() {
                return Err(app("unsupported or ambiguous transfer encoding"));
            }
            loop {
                let line = self.line(limit)?;
                let size = line
                    .split(|&b| b == b';')
                    .next()
                    .unwrap_or_default()
                    .trim_ascii();
                let size = digits(size, 16).ok_or_else(|| app("invalid chunk size"))?;
                if size == 0 {
                    while !self.line(limit)?.is_empty() {}
                    break;
                }
                self.take(size, &mut body, limit)?;
                if !self.line(limit)?.is_empty() {
                    return Err(app("invalid end of a chunk"));
                }
            }
        } else if let Some(length) = length {
            let size =
                digits(length.as_bytes(), 10).ok_or_else(|| app("invalid content length"))?;
            self.take(size, &mut body, limit)?;
        } else {
            keep = false;
            while self.more(limit)? {
                if self.read.len() > BODY {
                    return Err(app("a body of more than 64 MiB"));
                }
            }
            body.extend_from_slice(&self.read[self.used..]);
            self.used = self.read.len();
        }
        if self.used < self.read.len() {
            return Err(app(EXTRA));
        }
        if !keep {
            self.stream = None;
        }
        Ok(Raw {
            status,
            headers,
            body,
        })
    }

    /// The minor version, the status and the headers with names in lower case.
    #[allow(clippy::type_complexity)]
    fn head(&mut self, limit: Instant) -> Result<(u8, u16, Vec<(String, String)>), Fault> {
        let from = self.used;
        let first = text(&self.line(limit)?);
        let mut parts = first.splitn(3, ' ');
        let version = match parts.next() {
            Some("HTTP/1.1") => 1,
            Some("HTTP/1.0") => 0,
            _ => return Err(app("an answer that is not HTTP/1")),
        };
        let status = parts
            .next()
            .filter(|code| code.len() == 3)
            .and_then(|code| code.parse().ok())
            .filter(|code| *code >= 100)
            .ok_or_else(|| app("an answer without a status"))?;
        let mut headers = Vec::new();
        loop {
            let line = text(&self.line(limit)?);
            if line.is_empty() {
                return Ok((version, status, headers));
            }
            let (name, value) = line
                .split_once(':')
                .ok_or_else(|| app("an invalid header"))?;
            headers.push((name.to_ascii_lowercase(), value.trim().to_owned()));
            if self.used - from > HEAD {
                return Err(app("headers of more than 64 KiB"));
            }
        }
    }

    fn line(&mut self, limit: Instant) -> Result<Vec<u8>, Fault> {
        let mut seen = self.used;
        loop {
            if let Some(end) = self.read[seen..].iter().position(|&b| b == b'\n') {
                let line = &self.read[self.used..seen + end];
                let line = line.strip_suffix(b"\r").unwrap_or(line).to_vec();
                self.used = seen + end + 1;
                return Ok(line);
            }
            seen = self.read.len();
            if seen - self.used > HEAD {
                return Err(app("headers of more than 64 KiB"));
            }
            self.need(limit)?;
        }
    }

    fn take(&mut self, size: usize, body: &mut Vec<u8>, limit: Instant) -> Result<(), Fault> {
        if size > BODY || body.len() + size > BODY {
            return Err(app("a body of more than 64 MiB"));
        }
        while self.read.len() - self.used < size {
            self.need(limit)?;
        }
        body.extend_from_slice(&self.read[self.used..self.used + size]);
        self.used += size;
        Ok(())
    }

    fn need(&mut self, limit: Instant) -> Result<(), Fault> {
        if self.more(limit)? {
            return Ok(());
        }
        Err(app(if self.read.is_empty() {
            "the application closed the connection without an answer"
        } else {
            "the application closed the connection within its answer"
        }))
    }

    /// Read what has arrived. False at the end of the connection.
    fn more(&mut self, limit: Instant) -> Result<bool, Fault> {
        let stream = self.stream.as_mut().expect("an open connection");
        let mut bytes = [0; 16 << 10];
        loop {
            stream.set_read_timeout(Some(left(limit)?)).map_err(fault)?;
            match stream.read(&mut bytes) {
                Ok(count) => {
                    self.read.extend_from_slice(&bytes[..count]);
                    return Ok(count > 0);
                }
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) => return Err(fault(e)),
            }
        }
    }
}

/// What became of a connection while nobody used it.
enum Idle {
    Silent,
    Written,
    Ended,
}

fn idle(stream: &TcpStream) -> Idle {
    let seen = stream
        .set_nonblocking(true)
        .and_then(|()| stream.peek(&mut [0]));
    match seen {
        Ok(1..) => Idle::Written,
        Err(e) if e.kind() == ErrorKind::WouldBlock && stream.set_nonblocking(false).is_ok() => {
            Idle::Silent
        }
        _ => Idle::Ended,
    }
}

fn left(limit: Instant) -> Result<Duration, Fault> {
    let left = limit.saturating_duration_since(Instant::now());
    if left.is_zero() {
        return Err(app(LATE));
    }
    // The system counts in microseconds and takes zero for no limit.
    Ok(left.max(Duration::from_micros(1)))
}

const LATE: &str = "no whole answer in time";
const EXTRA: &str = "the application wrote more than its answer";

fn fault(error: io::Error) -> Fault {
    // Too many open files here or on the whole machine, or no free port or memory for another connection.
    let machine = matches!(error.raw_os_error(), Some(23 | 24))
        || error.kind() == ErrorKind::AddrNotAvailable;
    if machine {
        return Fault::Machine(format!(
            "this machine cannot open another connection: {error}"
        ));
    }
    match error.kind() {
        ErrorKind::WouldBlock | ErrorKind::TimedOut => app(LATE),
        ErrorKind::ConnectionRefused => app("the application refused the connection"),
        ErrorKind::ConnectionReset | ErrorKind::BrokenPipe | ErrorKind::ConnectionAborted => {
            app("the application broke the connection")
        }
        _ => app(error.to_string()),
    }
}

/// Only digits, where the standard library also takes a sign.
fn digits(text: &[u8], radix: u32) -> Option<usize> {
    let text = std::str::from_utf8(text).ok()?;
    let plain = !text.is_empty() && text.chars().all(|c| c.is_digit(radix));
    plain.then(|| usize::from_str_radix(text, radix).ok())?
}

/// HTTP headers hold one character for each byte.
fn text(bytes: &[u8]) -> String {
    bytes.iter().map(|&b| char::from(b)).collect()
}
