// One JSON object per line on stdout/stderr. Callers pass only fields that are
// safe to keep: tool names, outcomes, durations, error class names. Never a
// token, a header value, an argument value or an error message (a function's
// message can quote upstream payloads).

const LEVELS = { debug: 10, info: 20, warn: 30, error: 40 };

export function createLogger({ level = 'info', stream } = {}) {
  const threshold = LEVELS[level] ?? LEVELS.info;
  const write = (lvl, msg, fields) => {
    if (LEVELS[lvl] < threshold) return;
    const line = JSON.stringify({ time: new Date().toISOString(), level: lvl, msg, ...fields });
    (stream ?? (LEVELS[lvl] >= LEVELS.warn ? process.stderr : process.stdout)).write(line + '\n');
  };
  return {
    debug: (msg, fields) => write('debug', msg, fields),
    info: (msg, fields) => write('info', msg, fields),
    warn: (msg, fields) => write('warn', msg, fields),
    error: (msg, fields) => write('error', msg, fields),
  };
}

export const silentLogger = { debug() {}, info() {}, warn() {}, error() {} };
