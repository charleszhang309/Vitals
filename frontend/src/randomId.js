export function randomId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const parts = Array.from(crypto.getRandomValues(new Uint8Array(16)));
  parts[6] = (parts[6] & 15) | 64;
  parts[8] = (parts[8] & 63) | 128;
  const id = parts.map((part) => part.toString(16).padStart(2, '0')).join('');
  return [id.slice(0, 8), id.slice(8, 12), id.slice(12, 16), id.slice(16, 20), id.slice(20)].join('-');
}
