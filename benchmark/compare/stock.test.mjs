// The stock rule as cases of Node's own test runner: one test for each of its 31,209 inputs.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { Inventory } from '../../examples/stock/js/inventory.mjs'

for (let opening = 0; opening <= 100; opening++)
  for (let units = -1; units <= 101; units++)
    for (let action = 0; action <= 2; action++)
      test(`${opening} ${units} ${action}`, () => {
        const item = new Inventory(opening)
        const held = units > 0 && units <= opening ? units : 0
        const handle = [() => 0, (order) => item.cancel(order), (order) => item.ship(order)][action]
        assert.equal(item.reserve('A', units), held)
        assert.equal(item.available, opening - held)
        assert.equal(item.reserve('A', units), held)
        assert.equal(item.available, opening - held)
        assert.equal(item.reserve('A', 102), 0)
        assert.equal(item.available, opening - held)
        assert.equal(handle('A'), action ? held : 0)
        assert.equal(handle('A'), 0)
        assert.equal(item.shipped, action === 2 ? held : 0)
        assert.equal([...item.holds.values()].reduce((a, b) => a + b, 0), action ? 0 : held)
        assert.equal(item.available, action === 1 ? opening : opening - held)
        assert.equal(item.revision, held ? (action ? 2 : 1) : 0)
      })
