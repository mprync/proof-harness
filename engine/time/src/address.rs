//! Names and messages of connections, the same on every system. Nothing here allocates.
use crate::NAME;
use libc::{c_int, sockaddr, socklen_t};

/// Write an address as people do.
///
/// # Safety
/// `at` points to `size` readable bytes.
pub unsafe fn name(at: *const sockaddr, size: socklen_t) -> [u8; NAME] {
    let (mut name, mut end) = ([0; NAME], 0);
    let mut push = |byte: u8| {
        if end < NAME - 1 {
            name[end] = byte;
            end += 1;
        }
    };
    let number = |push: &mut dyn FnMut(u8), value: u16| {
        let mut unit = 10_000;
        while unit > 0 {
            if value >= unit || unit == 1 {
                push(b'0' + (value / unit % 10) as u8);
            }
            unit /= 10;
        }
    };
    match c_int::from((*at).sa_family) {
        libc::AF_INET => {
            let at = &*at.cast::<libc::sockaddr_in>();
            for (index, part) in at.sin_addr.s_addr.to_ne_bytes().into_iter().enumerate() {
                if index > 0 {
                    push(b'.');
                }
                number(&mut push, u16::from(part));
            }
            push(b':');
            number(&mut push, u16::from_be(at.sin_port));
        }
        libc::AF_INET6 => {
            let at = &*at.cast::<libc::sockaddr_in6>();
            push(b'[');
            for (index, pair) in at.sin6_addr.s6_addr.chunks(2).enumerate() {
                if index > 0 {
                    push(b':');
                }
                for digit in [pair[0] >> 4, pair[0] & 15, pair[1] >> 4, pair[1] & 15] {
                    push(b"0123456789abcdef"[usize::from(digit)]);
                }
            }
            push(b']');
            push(b':');
            number(&mut push, u16::from_be(at.sin6_port));
        }
        _ => {
            let path = (&raw const (*at.cast::<libc::sockaddr_un>()).sun_path).cast::<u8>();
            let offset = path as usize - at as usize;
            for index in 0..(size as usize).saturating_sub(offset) {
                match *path.add(index) {
                    0 if index > 0 => break,
                    byte => push(if byte == 0 { b'@' } else { byte }),
                }
            }
        }
    }
    name
}

/// The port of an address, zero for one inside this machine, and none for any other kind.
///
/// # Safety
/// `at` points to an address.
pub unsafe fn port(at: *const sockaddr) -> Option<u16> {
    let port = match c_int::from((*at).sa_family) {
        libc::AF_INET => (*at.cast::<libc::sockaddr_in>()).sin_port,
        libc::AF_INET6 => (*at.cast::<libc::sockaddr_in6>()).sin6_port,
        libc::AF_UNIX => 0,
        _ => return None,
    };
    Some(u16::from_be(port))
}

/// Only a name server answers every datagram.
pub const ANSWERS: u16 = 53;

/// The same kind of message to the same place.
pub fn mark(name: &[u8; NAME], size: u64) -> u64 {
    let start = size ^ 0xcbf2_9ce4_8422_2325;
    let hash = name.iter().fold(start, |hash, &byte| {
        (hash ^ u64::from(byte)).wrapping_mul(0x0100_0000_01b3)
    });
    hash.max(1)
}

/// True for a message that asks for nothing: MySQL's end of a prepared statement and the end of a name lookup on macOS.
pub fn needs_no_answer(message: &[u8]) -> bool {
    match message.len() {
        9 => message.starts_with(&[5, 0, 0, 0, 25]),
        28 => message.starts_with(&[0, 0, 0, 1, 0, 0, 0, 0]) && message[12..16] == [0, 0, 0, 63],
        _ => false,
    }
}
