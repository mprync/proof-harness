use std::io::{self, BufRead};

fn total(subtotal: i64) -> i64 {
    subtotal + 7
}

fn main() -> io::Result<()> {
    for line in io::stdin().lock().lines() {
        let line = line?;
        let subtotal = line
            .strip_prefix('[')
            .and_then(|s| s.strip_suffix(']'))
            .and_then(|s| s.trim().parse::<i64>().ok())
            .ok_or(io::ErrorKind::InvalidInput)?;
        println!("[{}]", total(subtotal));
    }
    Ok(())
}
