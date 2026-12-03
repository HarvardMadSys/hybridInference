/**
 * One of an account's model-written labels (Users → Portraits). Dashed and
 * violet so it never reads as a user tag, which carries limits; a label
 * carries none and only describes the account.
 */
export function LabelChip({ label }: { label: string }) {
  return (
    <span
      className="inline-flex items-center rounded-full border border-dashed border-violet-300 bg-violet-50 px-1.5 py-0.5 text-[11px] font-medium text-violet-700"
      title="Label written by the portrait model (not a tag)"
    >
      {label}
    </span>
  );
}
