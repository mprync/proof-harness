use crate::Plan;
use std::collections::HashMap;

/// The most bytes of distinct answers that one run holds.
pub const MOST: usize = 256 << 20;

/// An answer as the caller asked for it.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Shown {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

/// How often one answer came back, and the first request that got it.
#[derive(Debug, PartialEq, Eq)]
pub struct Answer {
    pub shown: Shown,
    pub count: u64,
    pub first: u64,
}

/// A whole answer as it arrived.
pub struct Raw {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Raw {
    pub fn answer(self, number: u64, plan: &Plan) -> Answer {
        let mut headers = self.headers;
        headers.retain(|(name, _)| plan.headers.contains(name));
        let body = if plan.bodies { self.body } else { Vec::new() };
        Answer {
            shown: Shown {
                status: self.status,
                headers,
                body,
            },
            count: 1,
            first: number,
        }
    }
}

#[derive(Default)]
pub struct Kept {
    each: Vec<Answer>,
    distinct: HashMap<Shown, (u64, u64)>,
}

impl Kept {
    /// Keep an answer and return how many bytes it added.
    pub fn add(&mut self, answer: Answer, each: bool) -> usize {
        let headers: usize = answer
            .shown
            .headers
            .iter()
            .map(|(k, v)| k.len() + v.len())
            .sum();
        let size = 64 + headers + answer.shown.body.len();
        if each {
            self.each.push(answer);
            return size;
        }
        let before = self.distinct.len();
        self.count(answer);
        if self.distinct.len() > before {
            size
        } else {
            0
        }
    }

    fn count(&mut self, answer: Answer) {
        let entry = self
            .distinct
            .entry(answer.shown)
            .or_insert((0, answer.first));
        *entry = (entry.0 + answer.count, entry.1.min(answer.first));
    }

    pub fn merge(&mut self, other: Kept) {
        self.each.extend(other.each);
        for (shown, (count, first)) in other.distinct {
            self.count(Answer {
                shown,
                count,
                first,
            });
        }
    }

    /// In the order of the requests, so the first wrong answer is the same one for every reader.
    pub fn into_answers(self) -> Vec<Answer> {
        let mut answers = self.each;
        answers.extend(
            self.distinct
                .into_iter()
                .map(|(shown, (count, first))| Answer {
                    shown,
                    count,
                    first,
                }),
        );
        answers.sort_by_key(|answer| answer.first);
        answers
    }
}
