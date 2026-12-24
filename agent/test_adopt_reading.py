import unittest

from .adopt.reading import titled

SPEC = """describe("tax", () => {
  it("is nothing for nothing", () => {
    expect(tax(0)).toBe(0);
  });

  it("adds", () => expect(tax(1)).toBe(2));

  it.each([1, 2])(
    "takes %s",
    (n) => {
      expect(tax(n)).toBe(n);
    },
  );

  it.each([
    "a=1",
    "b=1",
  ])("reads %s", (text) => {
    expect(tax(text)).toBe(1);
  });
});
"""


class Titled(unittest.TestCase):
    def test_a_test_is_found_by_its_title(self):
        lines = SPEC.split("\n")
        for name, first, last in (("a.ts::tax is nothing for nothing", 1, 4), ("a.js::tax > adds", 5, 6), ("a.ts::tax takes 2", 7, 13), ("a.ts::tax reads b=1", 14, 20)):
            with self.subTest(name):
                self.assertEqual(titled(SPEC, name), "\n".join(lines[first:last]))
        self.assertIsNone(titled(SPEC, "a.ts::tax subtracts"))

    def test_ruby_blocks_end_with_end(self):
        text = 'class A\n  test "adds" do\n    assert 1\n  end\nend\n'
        self.assertEqual(titled(text, "a.rb::A > adds"), '  test "adds" do\n    assert 1\n  end')


if __name__ == "__main__":
    unittest.main()
