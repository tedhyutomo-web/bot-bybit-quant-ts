export function logApiUsage(_entry: {
  provider: string;
  endpoint: string;
  status: string;
  latencyMs: number;
  errorMessage?: string;
}): void {
  // Kosongkan: logging SQLite dinonaktifkan untuk mode GitHub Actions
}
