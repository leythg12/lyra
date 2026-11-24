/** LYRA mark (four "sound bars" in a rounded tile) + wordmark. */
export function LogoMark({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" aria-hidden="true" focusable="false" className="logo-mark">
      <defs>
        <linearGradient id="lyra-g" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#6aa1ff" />
          <stop offset="1" stopColor="#3a6fe0" />
        </linearGradient>
      </defs>
      <rect width="64" height="64" rx="15" fill="#141417" />
      <g fill="none" stroke="url(#lyra-g)" strokeWidth="5.5" strokeLinecap="round">
        <path d="M18 25v14" />
        <path d="M27 16v32" />
        <path d="M36 22v20" />
        <path d="M45 28v8" />
      </g>
    </svg>
  );
}

export function Logo({ size = 28, wordmark = true }: { size?: number; wordmark?: boolean }) {
  return (
    <span className="logo" aria-label="LYRA">
      <LogoMark size={size} />
      {wordmark && (
        <svg height={size * 0.5} viewBox="0 0 84 20" aria-hidden="true" focusable="false" className="logo-word">
          <text x="0" y="16.5" fill="currentColor" fontFamily="var(--font-display)" fontWeight="700" fontSize="19" letterSpacing="4">LYRA</text>
        </svg>
      )}
    </span>
  );
}
