'use client';

import { useEffect, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { getPublicSiteUpdates, type PublicSiteUpdate } from '@/lib/api/updates';
import { useT } from '@/components/providers/useT';
import { useFormatter } from '@/lib/i18n/useFormatter';
import {
  LANDING_CARD,
  LANDING_CARD_BODY,
  LANDING_CARD_TITLE,
  LANDING_CHIP,
  LANDING_SECTION,
  LANDING_SECTION_BODY,
  LANDING_TEXT_LINK,
} from './landingStyles';
import { SectionHeading } from './SectionHeading';

export function Updates(): JSX.Element | null {
  const [updates, setUpdates] = useState<PublicSiteUpdate[]>([]);
  const t = useT();
  const fmt = useFormatter();
  const fmtDate = (s: string): string =>
    fmt.date(s, { month: 'short', day: 'numeric', year: 'numeric' });

  useEffect(() => {
    let active = true;
    getPublicSiteUpdates().then((res) => {
      if (active) setUpdates(res.updates);
    });
    return () => {
      active = false;
    };
  }, []);

  if (updates.length === 0) return null;

  return (
    <section className={LANDING_SECTION} aria-labelledby="landing-updates">
      <SectionHeading
        id="landing-updates"
        eyebrow={t('landing.updates.eyebrow', 'News')}
        title={t('landing.updates.title', 'Latest updates')}
      />
      <ul className={`${LANDING_SECTION_BODY} grid gap-4 md:grid-cols-2`}>
        {updates.map((u) => (
          <li key={u.id} className={`${LANDING_CARD} flex flex-col`}>
            <time
              dateTime={u.created_at}
              className={`${LANDING_CHIP} self-start bg-crimson/10 text-crimson`}
            >
              {fmtDate(u.created_at)}
            </time>
            <h3 className={`mt-4 ${LANDING_CARD_TITLE}`}>{u.title}</h3>
            {u.body && (
              <div
                className={`mt-1.5 ${LANDING_CARD_BODY} [&_a]:text-crimson [&_a]:underline [&_h2]:mt-2 [&_h2]:text-sm [&_h2]:font-semibold [&_ol]:my-1 [&_ol]:list-decimal [&_ol]:pl-5 [&_p]:my-1 [&_ul]:my-1 [&_ul]:list-disc [&_ul]:pl-5`}
              >
                <ReactMarkdown remarkPlugins={[remarkGfm]}>{u.body}</ReactMarkdown>
              </div>
            )}
            {u.link_url && (
              <a
                href={u.link_url}
                target="_blank"
                rel="noopener noreferrer"
                className={`mt-auto inline-block pt-3 ${LANDING_TEXT_LINK}`}
              >
                {u.link_label || t('chrome.updates.learn_more', 'Learn more')}
                <span aria-hidden> →</span>
              </a>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
