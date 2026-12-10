/**
 * Tell the documents that run the analytics counter when a page keeps a
 * credential for the tab.
 *
 * Such a document (src/components/analytics/PublicAnalytics.tsx) keeps no
 * credential and drops any it finds in the tab's sessionStorage. But the
 * browser may keep it in its back-forward cache, the counter still in it,
 * while a later page in the tab keeps one there, and show it again. So it holds
 * this channel open, and a page that keeps a credential for the tab -- the
 * OpenInfra page, its history password -- says so here: Chrome evicts a page
 * from its back-forward cache when a BroadcastChannel message reaches it there,
 * and the next visit loads that page afresh, which drops the credential before
 * the counter can be added.
 *
 * The message reaches such documents in every tab of this origin, not only
 * this one's; one evicted needlessly is only loaded afresh. It carries
 * nothing. A sign-in, which keeps the access token, says so on the accounts
 * channel (accountSync.ts), which such a document holds open too. This is a
 * channel of its own because that one's listeners act on what they hear.
 */

const CHANNEL = 'hybridinference:tab-credentials';

// One channel object per document, opened by the first call below and never
// closed: a document that runs the counter holds it for as long as it lasts.
// No object hears its own messages, and a document either holds the channel or
// announces on it, never both.
let channel: BroadcastChannel | null | undefined;

function documentChannel(): BroadcastChannel | null {
  if (channel === undefined) {
    try {
      channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(CHANNEL);
    } catch {
      channel = null;
    }
  }
  return channel;
}

/** Hold the channel open for the rest of this document's life. */
export function holdCredentialChannel(): void {
  documentChannel();
}

/** Tell every document that holds the channel that a tab has kept a credential. */
export function announceCredentialKept(): void {
  try {
    documentChannel()?.postMessage(null);
  } catch {
    // A cached page then has only its own drops when it is shown again.
  }
}
