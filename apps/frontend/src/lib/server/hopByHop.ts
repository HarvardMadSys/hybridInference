/** Connection-scoped headers (RFC 9110 §7.6.1), never relayed. */
const HOP_BY_HOP = [
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
];

/** The names a proxy drops from a message with this `Connection` header, in lower case. */
export function hopByHopHeaders(connection: string | null): Set<string> {
  const named = (connection || '').split(',').map((name) => name.trim().toLowerCase());
  return new Set([...HOP_BY_HOP, ...named.filter(Boolean)]);
}
