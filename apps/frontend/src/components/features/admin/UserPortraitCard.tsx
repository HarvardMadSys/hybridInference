'use client';

import Link from 'next/link';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { userDetailHref } from '@/app/dashboard/admin/users/lib/userLink';
import type { UserPortrait, UserPortraitRisk } from '@/lib/api/admin';
import { rehypeImagesAsLinks } from '@/lib/utils/markdownImages';

import { MARKDOWN_PROSE, PILL } from './adminStyles';
import { LabelChip } from './LabelChip';

const RISK_STYLE: Record<UserPortraitRisk, string> = {
  none: 'bg-gray-100 text-gray-600',
  low: 'bg-amber-50 text-amber-700',
  medium: 'bg-orange-100 text-orange-700',
  high: 'bg-red-100 text-red-700',
};

const NUMBER = new Intl.NumberFormat('en-US');
const COMPACT = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });

/** The day's measured activity, in one line. */
export function portraitStatsLine(portrait: UserPortrait): string {
  const s = portrait.stats ?? {};
  const parts = [`${NUMBER.format(s.requests ?? 0)} requests`];
  if (s.errors) parts.push(`${NUMBER.format(s.errors)} errors`);
  const tokens = (s.prompt_tokens ?? 0) + (s.completion_tokens ?? 0);
  if (tokens) parts.push(`${COMPACT.format(tokens)} tokens`);
  if (s.cost_usd) parts.push(`$${s.cost_usd.toFixed(2)}`);
  if (s.active_hours) parts.push(`${s.active_hours}h active`);
  if (s.sessions) parts.push(`${NUMBER.format(s.sessions)} sessions`);
  if (s.tool_requests) parts.push(`${NUMBER.format(s.tool_requests)} with tool calls`);
  return parts.join(' · ');
}

export function RiskPill({ risk }: { risk: UserPortraitRisk | null }) {
  if (!risk) return null;
  return <span className={`${PILL} ${RISK_STYLE[risk]}`}>risk: {risk}</span>;
}

/**
 * One account's portrait for one day. `showUser` adds the account and a link
 * to its detail panel (the day list); the user panel shows the day instead.
 */
export function UserPortraitCard({
  portrait,
  showUser = true,
}: {
  portrait: UserPortrait;
  showUser?: boolean;
}) {
  const label = portrait.email || portrait.user_name || portrait.user_id;
  const models = portrait.stats?.models ?? [];
  const clients = portrait.stats?.clients ?? [];
  return (
    <article className="rounded-lg border border-gray-200 bg-white p-4">
      <header className="flex flex-wrap items-center gap-2">
        {showUser ? (
          <Link
            href={userDetailHref(portrait.user_id)}
            className="text-[13px] font-semibold text-gray-900 hover:underline"
          >
            {label}
          </Link>
        ) : (
          <span className="text-[13px] font-semibold text-gray-900">{portrait.day}</span>
        )}
        {portrait.status === 'ok' && <RiskPill risk={portrait.risk} />}
        {portrait.status === 'no_content' && (
          <span className={`${PILL} bg-gray-100 text-gray-500`}>no stored prompts</span>
        )}
        {portrait.status === 'error' && (
          <span className={`${PILL} bg-red-50 text-red-600`}>analysis failed</span>
        )}
        {portrait.topics.map((topic) => (
          <span key={topic} className={`${PILL} bg-blue-50 text-blue-700`}>
            {topic}
          </span>
        ))}
        {showUser && (
          <Link
            href={userDetailHref(portrait.user_id)}
            aria-label={`Open account ${label}`}
            title="Open the account in Users to suspend it or change its limits"
            className="ml-auto rounded-md border border-gray-200 px-2.5 py-1 text-[12px] font-medium text-gray-700 hover:bg-gray-50"
          >
            Open account →
          </Link>
        )}
      </header>

      {portrait.labels.length > 0 && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1" aria-label="Labels">
          {portrait.labels.map((label) => (
            <LabelChip key={label} label={label} />
          ))}
        </div>
      )}
      <p className="mt-1 text-[11px] text-gray-500">{portraitStatsLine(portrait)}</p>
      {(models.length > 0 || clients.length > 0) && (
        <p className="mt-0.5 truncate text-[11px] text-gray-400">
          {models.map((m) => `${m.model} (${NUMBER.format(m.requests)})`).join(', ')}
          {models.length > 0 && clients.length > 0 ? ' · ' : ''}
          {clients.map((c) => c.client).join(', ')}
        </p>
      )}

      {portrait.portrait && (
        <p className="mt-3 text-[13px] leading-relaxed text-gray-800">{portrait.portrait}</p>
      )}
      {portrait.summary && (
        <div className={`mt-2 ${MARKDOWN_PROSE}`}>
          {/* Model output written from the account's own prompts: its images
              must not load in an administrator's browser. */}
          <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeImagesAsLinks]}>
            {portrait.summary}
          </ReactMarkdown>
        </div>
      )}
      {portrait.concerns && portrait.risk && portrait.risk !== 'none' && (
        <p className="mt-2 rounded-md bg-orange-50 px-3 py-2 text-[12px] text-orange-800">
          {portrait.concerns}
        </p>
      )}
      {portrait.status === 'error' && portrait.error && (
        <p className="mt-2 rounded-md bg-red-50 px-3 py-2 text-[12px] text-red-700">
          {portrait.error}
        </p>
      )}
      {portrait.status === 'ok' && (
        <p className="mt-3 text-[11px] text-gray-400" suppressHydrationWarning>
          {portrait.sampled_requests} sampled request{portrait.sampled_requests === 1 ? '' : 's'}
          {portrait.model ? ` · ${portrait.model}` : ''}
          {portrait.generated_at
            ? ` · written ${new Date(portrait.generated_at).toLocaleString('en-US')}`
            : ''}
        </p>
      )}
    </article>
  );
}
