//! Send rows again in another order, to catch answers that depend on earlier calls.
use crate::Request;
use sha2::{Digest, Sha256};
use std::ops::RangeInclusive;

/// The same process answers at least this many calls, unless the request says otherwise.
const CALLS: u64 = 1000;
/// A domain of up to this many rows runs every pair unasked. That is 4,097 calls.
const EVERY: u64 = 64;

/// Calls that let every row directly follow every row once, itself included.
fn pairs(req: &Request) -> u64 {
    req.count.saturating_mul(req.count).saturating_add(1)
}

/// Whether the repeat covers every ordered pair of rows, or only a sample of them.
pub fn every(req: &Request) -> bool {
    match req.calls {
        None => req.count <= EVERY,
        Some(calls) => pairs(req).saturating_add(req.count) <= calls,
    }
}

/// How many rows a passing exhaustive run repeats, before the process has answered enough calls.
pub fn repeated(req: &Request) -> u64 {
    if !req.exhaustive || req.fresh {
        0
    } else if every(req) {
        pairs(req)
    } else if req.count <= 64 {
        req.count.max(2) // A second reply sent too early cannot answer both.
    } else {
        (64 + req.count / 64).min(4096)
    }
}

/// The bounds on what a run in its own process may repeat. Copies that shared a slow proof
/// answered rows that the process itself then still owes.
pub fn bounds(req: &Request) -> RangeInclusive<u64> {
    let least = repeated(req);
    least.max(owed(req, req.count))..=least + owed(req, 0)
}

/// Every row that a passing run repeats, for a runner that keeps the application itself.
pub fn repeats(contract: &str, req: &Request) -> impl Iterator<Item = u64> {
    Order::new(contract, req).take(*bounds(req).start() as usize)
}

/// How many more calls a process owes that has already answered some.
pub(super) fn owed(req: &Request, served: u64) -> u64 {
    if !req.exhaustive || req.fresh {
        return 0;
    }
    req.calls.unwrap_or(CALLS).saturating_sub(served)
}

/// An endless order of rows. The same contract always gives the same one.
pub(super) enum Order {
    /// Block `row` alternates it with each later row, so that every pair runs once in each direction.
    Every {
        count: u64,
        row: u64,
        at: u64,
    },
    Sample {
        count: u64,
        state: u64,
    },
}

impl Order {
    pub fn new(contract: &str, req: &Request) -> Self {
        let count = req.count;
        if every(req) {
            return Self::Every {
                count,
                row: 0,
                at: 0,
            };
        }
        let digest = Sha256::digest(contract.as_bytes());
        let state = u64::from_le_bytes(digest[..8].try_into().unwrap());
        Self::Sample { count, state }
    }
}

impl Iterator for Order {
    type Item = u64;

    fn next(&mut self) -> Option<u64> {
        Some(match self {
            Self::Every { count, row, at } => {
                let next = if *at % 2 == 1 { *row } else { *row + *at / 2 };
                if next + 1 == *count && *at % 2 == 0 {
                    (*row, *at) = ((*row + 1) % *count, 0);
                } else {
                    *at += 1;
                }
                next
            }
            Self::Sample { count, state } => {
                *state = state.wrapping_add(0x9e37_79b9_7f4a_7c15);
                let mut z = *state;
                z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
                z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
                (z ^ (z >> 31)) % *count
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    fn asked(count: u64, calls: Option<u64>) -> Request {
        Request {
            exhaustive: true,
            count,
            calls,
            ..Request::default()
        }
    }

    #[test]
    fn every_row_directly_follows_every_row_once() {
        for count in [1, 2, 3, 4, 7, 63, 64] {
            let req = asked(count, None);
            assert!(every(&req));
            let rows: Vec<_> = Order::new("a", &req)
                .take(repeated(&req) as usize)
                .collect();
            assert!(rows.iter().all(|&row| row < count));
            let seen: HashSet<_> = rows.windows(2).map(|pair| (pair[0], pair[1])).collect();
            // As many pairs as steps, so none ran twice.
            assert_eq!(seen.len() as u64, count * count);
            assert_eq!(rows.len() as u64, count * count + 1);
            // The order goes round, so longer runs keep the same pairs.
            let twice: Vec<_> = Order::new("b", &req).take(2 * rows.len() - 1).collect();
            assert_eq!(twice[rows.len() - 1..], rows);
        }
    }

    #[test]
    fn a_larger_domain_samples_its_pairs() {
        for count in [65, 1000, 300_000, 100_000_000] {
            let req = asked(count, None);
            let order = |contract| -> Vec<_> { Order::new(contract, &req).take(100).collect() };
            assert!(!every(&req));
            assert!(order("a").iter().all(|&row| row < count));
            assert_eq!(order("a"), order("a"));
            assert_ne!(order("a"), order("b"));
            assert!(order("a").into_iter().collect::<HashSet<_>>().len() > 40);
        }
    }

    #[test]
    fn counts_what_a_run_repeats() {
        let size = |count| repeated(&asked(count, None));
        assert_eq!(
            [1, 2, 64, 65, 128, 4000, 1 << 20].map(size),
            [2, 5, 4097, 65, 66, 126, 4096]
        );
        // A number of calls decides whether the pairs fit, in both directions.
        assert!(every(&asked(300, Some(90_301))) && !every(&asked(300, Some(90_300))));
        assert_eq!(repeated(&asked(300, Some(90_301))), 90_001);
        assert!(!every(&asked(10, Some(110))));
        assert_eq!(repeated(&asked(10, Some(110))), 10);
        let fresh = Request {
            fresh: true,
            ..asked(9, None)
        };
        for req in [fresh, Request::default()] {
            assert_eq!((repeated(&req), owed(&req, 0)), (0, 0));
        }
        assert_eq!(owed(&asked(4, None), 21), 979);
        assert_eq!(bounds(&asked(4, None)), 996..=1017);
        assert_eq!(bounds(&asked(4000, None)), 126..=1126);
        assert_eq!(owed(&asked(4, Some(20)), 21), 0);
    }
}
