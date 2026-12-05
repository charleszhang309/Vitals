import assert from 'node:assert/strict';
import test from 'node:test';
import { copyDeckFields, readDeckJson, stringifyDeck } from '../src/deckJson.js';

test('editing another parameter preserves exponent types and every digit of large integers', async () => {
  const raw = '{"amount":1e+20,"integer":1000000000000000001,"text":"1e+20"}';
  const fields = await readDeckJson(new Response(raw));
  const changed = copyDeckFields(fields, 'text');
  changed.text = 'changed';
  assert.equal(stringifyDeck(changed), '{"amount":1e20,"integer":1000000000000000001,"text":"changed"}');
  const editedInteger = copyDeckFields(changed, 'integer');
  editedInteger.integer = 42;
  assert.equal(stringifyDeck(editedInteger), '{"amount":1e20,"integer":42,"text":"changed"}');
});
