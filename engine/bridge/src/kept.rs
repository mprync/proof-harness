//! The last words of a worker: which global data of the application its calls changed.
use crate::Result;
use serde::{Deserialize, Serialize};
use std::io::Read;

const LIMIT: u64 = 64 * 1024;

/// What the processes of a run say about the application's own global data. Two empty lists mean
/// that everything could be read and that nothing was different after the last call.
#[derive(Debug, Default, Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Kept {
    pub changed: Vec<String>,
    pub unread: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Farewell {
    #[serde(rename = "$kept")]
    kept: Kept,
}

impl Kept {
    /// Read to the end of a worker's output. Anything but one farewell line is an error.
    pub(super) fn read(output: &mut impl Read) -> Result<Option<Self>> {
        let mut text = Vec::new();
        output
            .take(LIMIT)
            .read_to_end(&mut text)
            .map_err(|e| e.to_string())?;
        if text.is_empty() {
            return Ok(None);
        }
        if let Some(first) = text.split_inclusive(|byte| *byte == b'\n').next() {
            crate::json::refused(first)?;
        }
        let line = text
            .strip_suffix(b"\n")
            .filter(|_| text.len() < LIMIT as usize);
        line.and_then(|line| serde_json::from_slice::<Farewell>(line).ok())
            .map(|farewell| Some(farewell.kept))
            .ok_or_else(|| "worker wrote extra data after completion".into())
    }

    fn join(mut self, other: Self) -> Self {
        for (all, more) in [
            (&mut self.changed, other.changed),
            (&mut self.unread, other.unread),
        ] {
            all.extend(more);
            all.sort_unstable();
            all.dedup();
        }
        self
    }

    /// One process that said nothing leaves the question open for all of them.
    pub(super) fn all(said: impl IntoIterator<Item = Option<Self>>) -> Option<Self> {
        said.into_iter()
            .try_fold(Self::default(), |all, one| Some(all.join(one?)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(text: &str) -> Result<Option<Kept>> {
        Kept::read(&mut text.as_bytes())
    }

    #[test]
    fn a_farewell_is_exactly_one_line() {
        assert_eq!(read("").unwrap(), None);
        let line = "{\"$kept\":{\"changed\":[\"a.B\"],\"unread\":[]}}\n";
        assert_eq!(read(line).unwrap().unwrap().changed, ["a.B"]);
        let long = format!(
            "{{\"$kept\":{{\"changed\":[\"{}\"],\"unread\":[]}}}}\n",
            "a".repeat(70_000)
        );
        for wrong in [
            &line[..line.len() - 1],
            &line.repeat(2),
            "[]\n",
            "{\"$kept\":{\"changed\":[]}}\n",
            "{\"$kept\":{\"changed\":[],\"unread\":[],\"pass\":true}}\n",
            &long,
        ] {
            assert!(read(wrong).unwrap_err().contains("extra data"));
        }
        assert_eq!(read("{\"$error\":\"why\"}\n").unwrap_err(), "why");
    }

    #[test]
    fn one_silent_process_leaves_the_question_open() {
        let said = |name: &str| {
            Some(Kept {
                changed: vec![name.into()],
                unread: vec![],
            })
        };
        assert_eq!(
            Kept::all([said("b"), said("a"), said("b")])
                .unwrap()
                .changed,
            ["a", "b"]
        );
        assert_eq!(Kept::all([said("b"), None]), None);
        assert_eq!(Kept::all([Some(Kept::default())]), Some(Kept::default()));
    }
}
