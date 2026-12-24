//! Counter-based sampling makes a case independent of batch size and worker count.
use crate::Plan;

// SplitMix64's finaliser, used solely to choose reproducible test inputs.
fn mix(mut x: u64) -> u64 {
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d049bb133111eb);
    x ^ (x >> 31)
}

impl Plan {
    pub fn case(&self, index: u64, seed: u64) -> Vec<i64> {
        let mut row = vec![0; self.inputs.len()];
        self.fill(index, seed, &mut row);
        row
    }
    /// Fill an existing row. The caller supplies one slot per input.
    pub fn fill(&self, index: u64, seed: u64, row: &mut [i64]) {
        assert_eq!(row.len(), self.inputs.len());
        if index < self.pinned.len() as u64 {
            row.copy_from_slice(&self.pinned[index as usize]);
            return;
        }
        let i = index - self.pinned.len() as u64;
        let mut stream = mix(i.wrapping_add(mix(seed)));
        for (k, (dst, d)) in row.iter_mut().zip(&self.inputs).enumerate() {
            stream = stream.wrapping_add(0x9e3779b97f4a7c15);
            let z = mix(stream);
            *dst = if i < 2 * self.inputs.len() as u64 {
                if i / 2 == k as u64 {
                    if i.is_multiple_of(2) {
                        d.lo
                    } else {
                        d.hi
                    }
                } else {
                    d.examples.first().copied().unwrap_or(d.lo)
                }
            } else if !d.examples.is_empty() && z & 3 != 0 {
                d.examples[((z >> 2) % d.examples.len() as u64) as usize]
            } else if let Some(rich) = &self.rich {
                rich.sample(k, z >> 2, mix)
            } else {
                let width = (d.hi as i128 - d.lo as i128 + 1) as u64;
                let offset = match width {
                    0 if d.examples.is_empty() => z,
                    // The example choice already consumed the low two bits of z.
                    0 => mix(z),
                    _ => mix(z) % width,
                };
                d.lo.wrapping_add(offset as i64)
            }
        }
    }
}
