'use client';

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from 'react';
import { createPortal } from 'react-dom';

import { popoverContainer, useAnchoredPopover } from '@/components/ui/anchoredPopover';

export interface PlaygroundModel {
  id: string;
  name: string;
  provider: string;
  providers: { id: string; name: string }[];
  reasoning_efforts?: string[];
  default_effort?: string | null;
}

interface ModelPickerProps {
  id?: string;
  models: PlaygroundModel[];
  value: string;
  onChange: (modelId: string) => void;
  disabled?: boolean;
  loading?: boolean;
  /** Shown instead of "No models available" when the list is empty for a known reason. */
  emptyLabel?: string;
}

function modelLabel(name: string): { name: string; detail?: string } {
  const match = name.match(/^(.*?)\s*(\([^()]*\))$/);
  return match && match[1] ? { name: match[1].trimEnd(), detail: match[2] } : { name };
}

export function ModelPicker({
  id,
  models,
  value,
  onChange,
  disabled = false,
  loading = false,
  emptyLabel = 'No models available',
}: ModelPickerProps) {
  const generatedId = useId();
  const triggerId = id ?? `model-picker-${generatedId}`;
  const listId = `${triggerId}-list`;
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [container, setContainer] = useState<HTMLElement | null>(null);
  const [popoverWidth, setPopoverWidth] = useState(320);
  const [activeId, setActiveId] = useState<string | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const optionRefs = useRef(new Map<string, HTMLDivElement>());
  const scrollActiveRef = useRef(true);
  const unavailable = disabled || loading || models.length === 0;
  const isOpen = open && !unavailable;
  const selected = models.find((model) => model.id === value);
  const selectedLabel = selected ? modelLabel(selected.name) : null;
  const placeholder = loading
    ? 'Loading models…'
    : models.length === 0
      ? emptyLabel
      : 'Select a model';

  const filtered = useMemo(() => {
    const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    return models.filter((model) => {
      const searchable = [
        model.name,
        model.id,
        model.provider,
        ...model.providers.flatMap((provider) => [provider.name, provider.id]),
      ]
        .join(' ')
        .toLocaleLowerCase();
      return terms.every((term) => searchable.includes(term));
    });
  }, [models, query]);
  const activeIndex = Math.max(
    0,
    filtered.findIndex((model) => model.id === activeId),
  );
  const activeModel = filtered[activeIndex];

  const close = useCallback((restoreFocus = false) => {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  const show = (last = false) => {
    if (unavailable) return;
    scrollActiveRef.current = true;
    setQuery('');
    setActiveId(selected?.id ?? (last ? models[models.length - 1]?.id : models[0]?.id) ?? null);
    // Inside the console's theme wrapper, so the dark appearance's rules reach
    // the popup just as they do the Provider select's.
    setContainer(popoverContainer(triggerRef.current));
    // Match the popup to its trigger: inside the narrow Configuration rail a
    // fixed width would spill past the rail and over the scrim.
    setPopoverWidth(triggerRef.current?.getBoundingClientRect().width ?? 320);
    setOpen(true);
  };

  const choose = (modelId: string) => {
    if (unavailable) return;
    if (modelId !== value) onChange(modelId);
    close(true);
  };

  useEffect(() => {
    if (unavailable) setOpen(false);
  }, [unavailable]);

  // Placement (below or flipped above, clamped to the viewport, following
  // scroll and resize) is the shared one every selection popup uses.
  const position = useAnchoredPopover(isOpen, triggerRef, popoverRef, {
    gap: 6,
    width: popoverWidth,
    maxHeight: 420,
    preferredHeight: 280,
  });

  // Focus the search once per opening, after the popup is placed: a browser
  // will not focus it while it is still hidden, and re-placing on scroll or
  // resize must not pull focus back to it.
  const placed = position.visibility !== 'hidden';
  const searchFocused = useRef(false);
  useLayoutEffect(() => {
    if (!isOpen) {
      searchFocused.current = false;
      return;
    }
    if (!placed || searchFocused.current) return;
    searchFocused.current = true;
    searchRef.current?.focus({ preventScroll: true });
  }, [isOpen, placed]);

  useEffect(() => {
    if (!isOpen) return;
    const dismissOutside = (event: Event) => {
      const target = event.target;
      if (
        target instanceof Node &&
        !popoverRef.current?.contains(target) &&
        !triggerRef.current?.contains(target)
      ) {
        close();
      }
    };
    document.addEventListener('pointerdown', dismissOutside);
    document.addEventListener('focusin', dismissOutside);
    return () => {
      document.removeEventListener('pointerdown', dismissOutside);
      document.removeEventListener('focusin', dismissOutside);
    };
  }, [isOpen, close]);

  useEffect(() => {
    if (isOpen && activeModel && scrollActiveRef.current) {
      optionRefs.current.get(activeModel.id)?.scrollIntoView({ block: 'nearest' });
    }
  }, [isOpen, activeModel]);

  const onSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (filtered.length) {
        const direction = event.key === 'ArrowDown' ? 1 : -1;
        const index = (activeIndex + direction + filtered.length) % filtered.length;
        scrollActiveRef.current = true;
        setActiveId(filtered[index].id);
      }
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (activeModel) choose(activeModel.id);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      close(true);
    } else if (event.key === 'Tab') {
      // Resume the sidebar's natural tab order instead of the portal's document position.
      close(true);
    }
  };

  return (
    <>
      <button
        id={triggerId}
        ref={triggerRef}
        type="button"
        disabled={unavailable}
        aria-label={`Model: ${selected?.name ?? placeholder}`}
        aria-haspopup="listbox"
        aria-expanded={isOpen}
        aria-controls={isOpen ? listId : undefined}
        title={selected ? `${selected.name}\n${selected.id}` : placeholder}
        onClick={() => (isOpen ? close() : show())}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            show(event.key === 'ArrowUp');
          } else if (event.key === 'Escape' && isOpen) {
            close();
          }
        }}
        className={`flex w-full items-center gap-3 rounded-lg border bg-white px-3 py-2.5 text-left text-sm outline-none transition hover:border-gray-300 focus-visible:border-gray-400 focus-visible:ring-2 focus-visible:ring-gray-400/30 disabled:cursor-not-allowed disabled:opacity-50 ${
          isOpen ? 'border-gray-400 ring-2 ring-gray-400/30' : 'border-gray-200'
        }`}
      >
        <span className="min-w-0 flex-1">
          <span className="block truncate font-medium text-gray-900">
            {selectedLabel?.name ?? placeholder}
          </span>
          {selected && (
            <span className="mt-0.5 block truncate text-xs text-gray-500">{selected.id}</span>
          )}
        </span>
        <svg
          aria-hidden="true"
          className={`h-4 w-4 shrink-0 text-gray-400 transition-transform ${isOpen ? 'rotate-180' : ''}`}
          viewBox="0 0 20 20"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
        >
          <path d="m5 7.5 5 5 5-5" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </button>

      {isOpen && container
        ? createPortal(
            <div
              ref={popoverRef}
              style={position}
              className="fixed z-50 flex flex-col overflow-hidden rounded-xl border border-gray-200 bg-white text-gray-900 shadow-lg"
            >
              <div className="shrink-0 border-b border-gray-100 p-2.5">
                <div className="flex items-center gap-2 rounded-lg border border-gray-200 bg-white px-3 focus-within:border-gray-400 focus-within:ring-1 focus-within:ring-gray-400/30">
                  <svg
                    aria-hidden="true"
                    className="h-4 w-4 shrink-0 text-gray-500"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                  >
                    <circle cx="8.5" cy="8.5" r="5.5" />
                    <path d="m12.5 12.5 4 4" strokeLinecap="round" />
                  </svg>
                  <input
                    ref={searchRef}
                    type="text"
                    role="combobox"
                    aria-label="Search models"
                    aria-autocomplete="list"
                    aria-expanded="true"
                    aria-controls={listId}
                    aria-activedescendant={activeModel ? `${listId}-${activeIndex}` : undefined}
                    value={query}
                    onChange={(event) => {
                      scrollActiveRef.current = true;
                      setQuery(event.target.value);
                      setActiveId(null);
                    }}
                    onKeyDown={onSearchKeyDown}
                    placeholder="Search models or providers…"
                    autoComplete="off"
                    spellCheck={false}
                    className="min-w-0 flex-1 bg-transparent py-2 text-sm text-gray-900 outline-none placeholder:text-gray-400"
                  />
                  <span aria-hidden="true" className="text-[10px] text-gray-400">
                    ESC
                  </span>
                </div>
                <div aria-live="polite" className="px-1 pt-2 text-xs text-gray-500">
                  {query.trim()
                    ? `${filtered.length} of ${models.length} models`
                    : `${models.length} ${models.length === 1 ? 'model' : 'models'}`}
                </div>
              </div>

              <div
                id={listId}
                role="listbox"
                aria-label="Models"
                className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-1.5"
              >
                {filtered.map((model, index) => {
                  const label = modelLabel(model.name);
                  const isSelected = model.id === value;
                  const isActive = model.id === activeModel?.id;
                  return (
                    <div
                      key={model.id}
                      id={`${listId}-${index}`}
                      ref={(element) => {
                        if (element) optionRefs.current.set(model.id, element);
                        else optionRefs.current.delete(model.id);
                      }}
                      role="option"
                      aria-label={`${model.name}, ${model.id}`}
                      aria-selected={isSelected}
                      onPointerMove={() => {
                        scrollActiveRef.current = false;
                        setActiveId(model.id);
                      }}
                      onMouseDown={(event) => event.preventDefault()}
                      onClick={() => choose(model.id)}
                      className={`flex cursor-pointer items-start gap-3 rounded-lg px-3 py-2.5 outline-none transition-colors ${
                        isActive ? 'bg-gray-100' : isSelected ? 'bg-gray-50' : 'hover:bg-gray-50'
                      }`}
                    >
                      <span className="min-w-0 flex-1">
                        <span className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                          <span className="max-w-full break-words text-sm font-medium leading-5 text-gray-900">
                            {label.name}
                          </span>
                          {label.detail && (
                            <span className="max-w-full rounded bg-gray-100 px-1.5 py-0.5 text-[11px] leading-4 text-gray-500">
                              {label.detail}
                            </span>
                          )}
                        </span>
                        <span className="mt-0.5 block break-all text-xs leading-4 text-gray-500">
                          {model.id}
                        </span>
                      </span>
                      {isSelected && (
                        <svg
                          aria-hidden="true"
                          className="mt-0.5 h-4 w-4 shrink-0 text-gray-900"
                          viewBox="0 0 20 20"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="1.8"
                        >
                          <path d="m4 10 4 4 8-8" strokeLinecap="round" strokeLinejoin="round" />
                        </svg>
                      )}
                    </div>
                  );
                })}
              </div>

              {filtered.length === 0 && (
                <div className="px-6 py-8 text-center">
                  <p className="text-sm font-medium text-gray-800">No models found</p>
                  <p className="mt-1 text-xs text-gray-500">
                    Try another model name, ID, or provider.
                  </p>
                </div>
              )}
            </div>,
            container,
          )
        : null}
    </>
  );
}
