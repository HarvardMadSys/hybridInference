/** A human label for an internal provider/adapter key. */
export function adapterLabel(provider: string): string {
  const labels: Record<string, string> = {
    openai_compat: 'OpenAI-compatible',
    router: 'Gateway router',
    anthropic: 'Anthropic',
    openrouter: 'OpenRouter',
    gemini: 'Gemini',
    claude: 'Claude',
  };
  return labels[provider] ?? provider;
}
