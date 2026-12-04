export function formatMakassarTime(timestampMs: number): string {
  try {
    const formatter = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Makassar',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
    return `${formatter.format(new Date(timestampMs))} WITA`;
  } catch {
    // Deterministic fallback for UTC+8 if Intl timezone data is constrained
    const wita = new Date(timestampMs + 8 * 3600 * 1000);
    const iso = wita.toISOString().replace('T', ' ').slice(0, 19);
    return `${iso} WITA`;
  }
}

export const formatJakartaTime = formatMakassarTime;

export function formatIdr(amountIdr: number): string {
  return `Rp${Math.round(amountIdr).toLocaleString('id-ID')}`;
}

export function formatPrice(price: number): string {
  if (!Number.isFinite(price)) return '—';
  if (price >= 1000) return price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (price >= 10) return price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
  if (price >= 1) return price.toLocaleString('en-US', { minimumFractionDigits: 3, maximumFractionDigits: 4 });
  return price.toLocaleString('en-US', { minimumFractionDigits: 4, maximumFractionDigits: 6 });
}
