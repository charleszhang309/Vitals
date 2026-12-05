// A JS Number cannot distinguish a large integer plugin argument from a float
// written in exponent notation. Keep the wire spelling with its owning object.
const originals = new WeakMap();
const tokens = /"(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?/gi;
const large = value => typeof value === 'number' && Math.abs(value) > Number.MAX_SAFE_INTEGER;

export async function readDeckJson(response) {
  const text = await response.text();
  const value = JSON.parse(text);
  if (!/\d{16}|\d[eE][+-]?\d/.test(text)) return value;
  const spellings = text.replace(tokens, token =>
    !token.startsWith('"') && large(Number(token)) ? JSON.stringify(token) : token);
  if (spellings !== text) remember(value, JSON.parse(spellings));
  return value;
}

function remember(object, source) {
  if (!object || typeof object !== 'object') return;
  for (const [key, value] of Object.entries(object)) {
    if (large(value)) {
      if (!originals.has(object)) originals.set(object, new Map());
      originals.get(object).set(key, source[key].replace(/[eE]\+?/, 'e'));
    } else if (value && typeof value === 'object') {
      remember(value, source[key]);
    }
  }
}

export function copyDeckFields(fields, editedKey) {
  const copy = { ...fields };
  if (originals.has(fields)) {
    const unchanged = new Map(originals.get(fields));
    unchanged.delete(editedKey);
    originals.set(copy, unchanged);
  }
  return copy;
}

export function stringifyDeck(layout) {
  const spellings = [];
  const json = JSON.stringify(layout, function (key, value) {
    if (large(value)) {
      const raw = originals.get(this)?.get(key);
      spellings.push(raw !== undefined && Number(raw) === value ? raw : JSON.stringify(value));
    }
    return value;
  });
  if (!spellings.length) return json;
  let index = 0;
  return json.replace(tokens, token =>
    !token.startsWith('"') && large(Number(token)) ? spellings[index++] : token);
}
