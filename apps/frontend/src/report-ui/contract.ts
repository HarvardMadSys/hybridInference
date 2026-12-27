import type { ComponentType } from 'react';

/** Trusted, compiled-in administrator panels. The backend still controls access. */
export interface RowScore {
  score: number;
  confidence: number;
  band: string;
  insufficient_data: boolean;
}

export interface RowLabels {
  day: string;
  labels: string[];
}

type UserPanel = ComponentType<{ userId: string }>;
type Settings = ComponentType<{
  onToast: (message: string) => void;
  onUnsavedChange?: (count: number) => void;
}>;

export interface ReportUI {
  insights?: {
    Settings: Settings;
    User: UserPanel;
  };
  portraits?: {
    Page: ComponentType;
    User: UserPanel;
    labels: (ids: string[]) => Promise<Record<string, RowLabels>>;
  };
  automation?: {
    User: UserPanel;
    Badge: ComponentType<{ value: RowScore }>;
    scores: (ids: string[]) => Promise<Record<string, RowScore>>;
    compare: (a: RowScore | undefined, b: RowScore | undefined, dir: 'asc' | 'desc') => number;
  };
  DuplicateAccounts?: ComponentType;
  PublicStats?: ComponentType;
}
