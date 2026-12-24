// Two pure functions with the same answers. One takes a millisecond.
export const quick = n => n

export function slow(n) {
  const end = performance.now() + 1
  while (performance.now() < end);
  return n
}
