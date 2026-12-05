/**
 * A request's error on one truncated line. `queued` is a "model queued" answer,
 * a wait for capacity rather than a failure, so it is not drawn in red.
 */
export function InlineErrorText({
  message,
  size = 'sm',
  tone = 'error',
}: {
  message: string;
  size?: 'sm' | 'xs';
  tone?: 'error' | 'queued';
}) {
  const textSize = size === 'xs' ? 'text-[11px]' : 'text-xs';
  const color = tone === 'queued' ? 'text-violet-700' : 'text-red-600';
  return (
    <p className={`mt-0.5 max-w-[280px] truncate ${color} ${textSize}`} title={message}>
      {message}
    </p>
  );
}
