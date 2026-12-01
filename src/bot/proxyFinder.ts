const BYBIT_TIME_URL = 'https://api.bybit.com/v5/market/time';

async function testProxyForBybit(proxyUrl?: string): Promise<boolean> {
  try {
    const res = await fetch(BYBIT_TIME_URL, {
      headers: { Accept: 'application/json', 'User-Agent': 'Mozilla/5.0' },
      signal: AbortSignal.timeout(4000),
      ...(proxyUrl ? { proxy: proxyUrl } : {}),
    } as RequestInit);
    if (!res.ok) return false;
    const json = (await res.json()) as { retCode?: number };
    return json.retCode === 0;
  } catch {
    return false;
  }
}

export async function setupNonUsBybitProxy(): Promise<string | null> {
  // 1. Jika ada PROXY_URL khusus di GitHub Secrets, utamakan itu
  const customProxy = process.env.PROXY_URL?.trim();
  if (customProxy) {
    if (await testProxyForBybit(customProxy)) {
      console.log('✅ Menggunakan PROXY_URL khusus dari Secrets.');
      return customProxy;
    }
    console.warn('⚠️ PROXY_URL khusus gagal merespon, mencoba jalur lain...');
  }

  // 2. Cek koneksi langsung (lolos jika runner tidak diblokir Bybit)
  if (await testProxyForBybit()) {
    console.log('✅ Koneksi langsung ke Bybit V5 lolos tanpa proxy!');
    return null;
  }

  // 3. Cari proxy publik Non-AS (Asia/Eropa) seperti di skrip Python
  console.log('🔍 Koneksi langsung terblokir. Mencari proxy Non-AS (Asia/Eropa)...');
  const sources = [
    'https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=3000&country=SG,JP,ID,HK,DE,NL,GB,FR&ssl=yes&anonymity=all',
    'https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt',
  ];

  const candidates: string[] = [];
  for (const url of sources) {
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(6000) });
      const text = await res.text();
      const lines = text
        .split('\n')
        .map((l) => l.trim())
        .filter((l) => l.includes(':'))
        .slice(0, 60);
      candidates.push(...lines);
    } catch {
      continue;
    }
  }

  // Uji paralel per batch 20 proxy agar cepat
  for (let i = 0; i < candidates.length; i += 20) {
    const batch = candidates.slice(i, i + 20);
    try {
      const working = await Promise.any(
        batch.map(async (addr) => {
          const proxyUrl = `http://${addr}`;
          const ok = await testProxyForBybit(proxyUrl);
          if (!ok) throw new Error('fail');
          return proxyUrl;
        })
      );
      console.log(`✅ Jalur Non-AS ditemukan (${working}) -> Tembus Bybit!`);
      return working;
    } catch {
      continue;
    }
  }

  console.warn('⚠️ Tidak ada proxy publik yang merespon. Bot akan fallback ke mode DEMO.');
  return null;
}
