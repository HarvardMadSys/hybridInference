'use client';

import { useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { AdminLoading } from '@/components/features/admin/AdminPrimitives';
import { MARKDOWN_PROSE } from '@/components/features/admin/adminStyles';
import { RiskPill } from '@/components/features/admin/UserPortraitCard';
import {
  getUserPortraitMonth,
  writeUserPortraitMonth,
  type UserPortraitMonth as Month,
  type UserPortraitMonthStats,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import { rehypeImagesAsLinks } from '@/lib/utils/markdownImages';

const NUMBER = new Intl.NumberFormat('en-US');
const COMPACT = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });

function count(n: number, word: string): string {
  return `${NUMBER.format(n)} ${word}${n === 1 ? '' : 's'}`;
}

/** The days with a portrait the model can read: those at some risk level. */
export function contentDays(stats: UserPortraitMonthStats): number {
  return Object.values(stats.risk_days).reduce<number>((sum, n) => sum + (n ?? 0), 0);
}

/** "1 high · 2 medium" over the portrayed days, or '' when none raised a risk. */
function riskLine(stats: UserPortraitMonthStats): string {
  return (['high', 'medium', 'low'] as const)
    .filter((level) => (stats.risk_days[level] ?? 0) > 0)
    .map((level) => `${stats.risk_days[level]} ${level}`)
    .join(' · ');
}

/**
 * The account's past 30 UTC days, above its daily portraits: the numbers
 * (every day's spend and requests; the topics, risks and models of the
 * portrayed days) and the model-written summary of the month, which an
 * administrator writes on request and rewrites once newer days arrive.
 */
export function UserPortraitMonth({ userId }: { userId: string }) {
  const [month, setMonth] = useState<Month | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The account whose summary is being written, if any.
  const [writingFor, setWritingFor] = useState<string | null>(null);
  const writing = writingFor === userId;
  // The account on screen, so an answer for an earlier one is dropped.
  const current = useRef(userId);

  useEffect(() => {
    current.current = userId;
    let live = true;
    setMonth(null);
    setError(null);
    getUserPortraitMonth(userId)
      .then((m) => live && setMonth(m))
      .catch((e) => live && setError(getErrorMessage(e)));
    return () => {
      live = false;
    };
  }, [userId]);

  const write = async () => {
    const forUser = userId;
    setWritingFor(forUser);
    setError(null);
    try {
      const written = await writeUserPortraitMonth(forUser);
      if (current.current === forUser) setMonth(written);
    } catch (e) {
      if (current.current === forUser) setError(getErrorMessage(e));
    } finally {
      setWritingFor((w) => (w === forUser ? null : w));
    }
  };

  const stats = month?.stats;
  const summary = month?.summary ?? null;
  const readable = stats ? contentDays(stats) : 0;
  const risks = stats ? riskLine(stats) : '';
  const coversOtherDays =
    !!summary &&
    !!month &&
    (summary.period_start !== month.period_start || summary.period_end !== month.period_end);

  return (
    <section
      aria-label="Past 30 days"
      className="space-y-2 rounded-md border border-gray-100 bg-gray-50 p-3"
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
          Past 30 days
        </span>
        {month && (
          <span className="text-[11px] text-gray-400">
            {month.period_start} – {month.period_end}
          </span>
        )}
        {month && (
          <button
            type="button"
            onClick={write}
            disabled={writing || readable === 0}
            title={
              readable === 0
                ? 'No portrait with content in these 30 days'
                : 'The analysis model reads these days’ portraits and writes a summary'
            }
            className="ml-auto rounded-md border border-gray-200 bg-white px-2.5 py-1 text-[12px] font-medium text-gray-700 hover:bg-gray-100 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {writing ? 'Summarizing…' : summary ? 'Rewrite summary' : 'Summarize'}
          </button>
        )}
      </div>

      {!month && !error && <AdminLoading size="sm" />}

      {stats && (
        <div className="space-y-0.5 text-[12px] text-gray-600">
          <p className="text-gray-800">
            {count(stats.active_days, 'active day')} · ${stats.cost_usd.toFixed(2)} ·{' '}
            {count(stats.requests, 'request')} · {count(stats.portrayed_days, 'portrayed day')}
          </p>
          {risks && <p>Risk on portrayed days: {risks}</p>}
          {stats.topics.length > 0 && (
            <p>
              Topics:{' '}
              {stats.topics
                .map((t, i) =>
                  i === 0 ? `${t.topic} (${count(t.days, 'day')})` : `${t.topic} (${t.days})`,
                )
                .join(' · ')}
            </p>
          )}
          {stats.models.length > 0 && (
            <p className="text-[11px] text-gray-400">
              Models:{' '}
              {stats.models.map((m) => `${m.model} (${COMPACT.format(m.requests)})`).join(' · ')}
            </p>
          )}
        </div>
      )}

      {month && summary && (
        <div className="space-y-1.5 border-t border-gray-200 pt-2">
          <div className="flex flex-wrap items-center gap-2">
            <RiskPill risk={summary.risk} />
            {month.newer_days > 0 && (
              <span className="text-[11px] text-amber-700">
                {count(month.newer_days, 'newer portrait')} since: rewrite to include{' '}
                {month.newer_days === 1 ? 'it' : 'them'}
              </span>
            )}
          </div>
          <p className="text-[13px] leading-relaxed text-gray-800">{summary.overview}</p>
          {summary.summary && (
            <div className={MARKDOWN_PROSE}>
              {/* Written from the daily portraits, which quote the account's
                  prompts: its images must not load in an administrator's browser. */}
              <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeImagesAsLinks]}>
                {summary.summary}
              </ReactMarkdown>
            </div>
          )}
          {summary.concerns && <p className="text-[12px] text-orange-700">{summary.concerns}</p>}
          <p className="text-[11px] text-gray-400">
            Written {new Date(summary.generated_at).toLocaleString('en-US')}
            {summary.model ? ` by ${summary.model}` : ''} from{' '}
            {count(summary.days, 'daily portrait')}
            {coversOtherDays ? ` (${summary.period_start} – ${summary.period_end})` : ''}
          </p>
        </div>
      )}

      {month && !summary && (
        <p className="text-[12px] text-gray-500">
          {readable === 0
            ? 'No portrait with content in these 30 days to summarize.'
            : 'No summary yet: Summarize has the analysis model read these days’ portraits and write one.'}
        </p>
      )}

      {error && <p className="text-[12px] text-red-600">{error}</p>}
    </section>
  );
}
