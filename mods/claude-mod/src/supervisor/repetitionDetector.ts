/**
 * P1: degenerate output-loop detection for swarm LLM workers.
 *
 * Post-mortem pipe_mx5ph75prfsi: a/xmtp/mimo-v2.6-pro streamed the same closing sentence for 687s
 * (11.5 min). Every streamed chunk reset the liveness watchdog's recordOutput(), so the idle timeout
 * never fired and the worker burned its whole slot on nothing. This detector watches ONLY assistant
 * prose (never tool results or raw stdout, so a worker repeating test logs or table rows cannot
 * false-positive) through a bounded, normalized sliding buffer.
 *
 * Two rules trigger on the normalized buffer (lowercased, whitespace/punctuation runs folded into
 * single spaces, so repeats separated by such separators still line up):
 *  A. some block of >= REPETITION_MIN_BLOCK_CHARS normalized chars repeats >= REPETITION_CONSECUTIVE_REPEATS
 *     times back-to-back at the tail (copies separated by nothing or one separator);
 *  B. some block repeats >= REPETITION_WINDOW_REPEATS times inside the last REPETITION_WINDOW_CHARS
 *     chars while covering >= REPETITION_MIN_COVERAGE of that window (loops interleaved with short
 *     interjections rather than strictly adjacent copies).
 */

export const REPETITION_MIN_BLOCK_CHARS = 32;    // a "phrase" must be at least this long (normalized)
export const REPETITION_CONSECUTIVE_REPEATS = 6; // rule A: back-to-back repeats of one phrase
export const REPETITION_WINDOW_REPEATS = 8;      // rule B: repeats inside the tail window
export const REPETITION_WINDOW_CHARS = 1024;     // rule B window: the last 1024 chars
export const REPETITION_MIN_COVERAGE = 0.75;     // rule B: repeats cover >= 75% of the window
export const REPETITION_BUFFER_CHARS = 8192;     // bounded sliding buffer of normalized assistant text

export interface RepetitionHit {
  looped: boolean;
  /** the repeated block (normalized), when looped */
  snippet?: string;
  /** how many repeats were counted for the rule that fired */
  count?: number;
}

export class RepetitionDetector {
  private buffer = '';

  /** Lowercase; collapse every non-letter/non-digit run (whitespace, punctuation, markdown) into one
   *  space so repeats separated by such separators still line up. Unicode letters/digits are kept. */
  private normalize(text: string): string {
    return text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  }

  /** Feed one assistant-text block; returns whether a degenerate loop is detectable now. */
  public feed(text: string): RepetitionHit {
    const chunk = this.normalize(String(text || ''));
    if (chunk) {
      this.buffer = this.buffer ? `${this.buffer} ${chunk}` : chunk;
      if (this.buffer.length > REPETITION_BUFFER_CHARS) this.buffer = this.buffer.slice(-REPETITION_BUFFER_CHARS);
    }
    return this.check();
  }

  public reset(): void {
    this.buffer = '';
  }

  /** Current normalized buffer, for tests and diagnostics. */
  public get normalized(): string {
    return this.buffer;
  }

  private check(): RepetitionHit {
    const buf = this.buffer.replace(/\s+$/, '');
    if (buf.length < REPETITION_MIN_BLOCK_CHARS * REPETITION_CONSECUTIVE_REPEATS) return { looped: false };
    // Rule A: a >=32-char block repeating 6+ times back-to-back at the tail. Loops keep repeating
    // until killed, so tail-anchoring never misses an ongoing loop and never flags prose that merely
    // contained a repetition earlier.
    for (let len = REPETITION_MIN_BLOCK_CHARS; len * REPETITION_CONSECUTIVE_REPEATS <= buf.length; len++) {
      const block = buf.slice(buf.length - len);
      const count = this.tailRepeatCount(buf, block, REPETITION_CONSECUTIVE_REPEATS);
      if (count >= REPETITION_CONSECUTIVE_REPEATS) return { looped: true, snippet: block, count };
    }
    // Rule B: >=8 repeats dominating the last 1024 chars — catches loops whose copies are interleaved
    // with short interjections instead of being strictly adjacent.
    if (buf.length >= REPETITION_WINDOW_CHARS) {
      const hit = this.windowRepeatHit(buf);
      if (hit.looped) return hit;
    }
    return { looped: false };
  }

  /** How many times `block` repeats ending at the buffer tail; copies may be separated by one space. */
  private tailRepeatCount(buf: string, block: string, needed: number): number {
    const len = block.length;
    let end = buf.length;
    let count = 1;
    while (count < needed) {
      let prevEnd = end - len;
      if (prevEnd <= 0) break;
      if (buf[prevEnd - 1] === ' ') prevEnd--; // one normalized separator between copies
      const prevStart = prevEnd - len;
      if (prevStart < 0 || buf.slice(prevStart, prevEnd) !== block) break;
      end = prevEnd;
      count++;
    }
    return count;
  }

  private windowRepeatHit(buf: string): RepetitionHit {
    const window = buf.slice(-REPETITION_WINDOW_CHARS);
    for (let len = REPETITION_MIN_BLOCK_CHARS; len * REPETITION_WINDOW_REPEATS <= window.length; len++) {
      const block = buf.slice(buf.length - len);
      let count = 0;
      for (let at = window.indexOf(block); at >= 0; at = window.indexOf(block, at + len)) count++;
      if (count >= REPETITION_WINDOW_REPEATS && count * len >= REPETITION_MIN_COVERAGE * window.length) {
        return { looped: true, snippet: block, count };
      }
    }
    return { looped: false };
  }
}
