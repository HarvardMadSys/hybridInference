/** Next calls this once, before its server answers the first request. */
export async function register(): Promise<void> {
  // `next dev` reloads its pages over a WebSocket.
  if (process.env.NEXT_RUNTIME === 'nodejs' && process.env.NODE_ENV === 'production') {
    const { installRequestGuard } = await import('@/lib/server/requestGuard');
    installRequestGuard();
  }
}
