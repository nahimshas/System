// ─── Per-device bet tracking (Dec 12 2026, user request) ─────────────────────
//
// The user bets 2–4 of the cards in the PWA and wants a push for every event
// that touches THOSE bets only — a rebound for his rebounds prop, a goal in his
// hockey game — while a friend on the same PWA tracks different bets.
//
// HOW IT IS KEYED
//   Each phone already has its own push subscription (SUBSCRIPTIONS KV, key
//   `sub:<hash>`). A check mark on a card posts that phone's full list of
//   checked bets to /track, stored under the SAME hash. No accounts needed:
//   per-subscription IS per-person.
//
// USER RULES (Dec 12 2026) — do not change without asking:
//   • A checked bet notifies EVEN IF that tab's bell is off (the check is the
//     user saying "this one, not the whole tab").
//   • Props: a push on EVERY change of the player's stat. Once a prop is
//     decided mid-game (a Yes reaches its rung, a No is reached) it goes
//     quiet — no more pushes for that bet.
//   • ⚠️ Yardage is NOT decided mid-game: a back tackled for a loss can drop
//     back under the line. Yards props keep reporting and settle only at the
//     final whistle (REVERSIBLE below).
//   • Hockey / soccer / football / baseball game bets: every score is pushed.
//   • Basketball game bets: a score changes every ~30 seconds, so pushing it
//     is spam. Instead: start, end of each quarter, the final, a mid-game
//     clinch on a total, and a lead/cover FLIP — debounced (the new state must
//     hold for two checks a minute apart) and rate-limited (one flip push per
//     FLIP_COOLDOWN_MS, shortened in the last five minutes, when flips matter).
//
// ⚠️ KV WRITE BUDGET. The free plan allows 1,000 KV writes a day, shared with
// the rest of this worker. So:
//   • ALL tracking state lives in ONE key (`trk:state`), written at most once
//     per cron tick and only when something changed.
//   • State is per BET, not per phone — two friends on the same bet cost one
//     write, not two.
//   • The state write happens BEFORE any push is sent. If the write fails (for
//     instance the daily limit is used up) nothing is sent this tick, so a
//     failure can only ever make us quiet — never repeat the same push every
//     minute.
//
// ⚠️ THE PROP STAT FUNCTIONS BELOW ARE A PORT of the PWA's own
// (src/report/templates/_report_js.html: propBoxTarget, getSummedPlayerStat,
// getNbaPlayerStat, the MLB helpers, PROP_STAT_KEY[_BY_SPORT]). The worker and
// the page are separate bundles, so the code cannot be shared — instead
// tests/test_bet_tracking.py runs BOTH on the same box scores and fails if they
// ever disagree. Change one, change the other.

export const TRACK_TTL_S       = 3 * 86400;      // a checked bet lives 3 days
const MAX_BETS_PER_DEVICE       = 40;
const STATE_KEY                 = 'trk:state';
const INDEX_KEY                 = 'trk:index';
const SEL_PREFIX                = 'trk:sel:';
const ACTIVE_BEFORE_MS          = 15 * 60 * 1000;       // start watching 15 min early
const ACTIVE_AFTER_MS           = 9 * 3600 * 1000;      // give up 9h after start
const STATE_KEEP_MS             = 2 * 86400 * 1000;
export const MAX_EVENTS_PER_RUN  = 3;                     // games read per run (CPU budget)
export const FLIP_COOLDOWN_MS     = 8 * 60 * 1000;
export const FLIP_COOLDOWN_LATE_MS = 2 * 60 * 1000;
const FLIP_CONFIRM_MS           = 50 * 1000;            // two checks a minute apart

// Sports where every score is an event worth a push. Basketball is the only
// family left out, and it is identified by the ESPN path, not a sport list —
// a new basketball league needs no change here.
export function scoresAreEvents(path) {
  return !/^basketball\//.test(String(path || ''));
}

// Props whose stat can go DOWN during a game — never decided before the final.
export const REVERSIBLE = /yards/i;

const SPORT_EMOJI = {
  basketball: '🏀', hockey: '🏒', football: '🏈', baseball: '⚾', soccer: '⚽', cricket: '🏏',
};
function emojiFor(path) { return SPORT_EMOJI[String(path || '').split('/')[0]] || '🏆'; }

// ─── Name resolution + box-score reading — PORT of the PWA (see header) ─────

function stripAccents(s) {
  if (s && s.normalize) return s.normalize('NFD').replace(/[̀-ͯ]/g, '');
  return s;
}
const PROP_NAME_SUFFIX = { jr: 1, sr: 1, ii: 1, iii: 1, iv: 1, v: 1 };
export function propNameKey(s) {
  s = stripAccents(String(s || '')).toLowerCase();
  s = s.replace(/[.'’`]/g, '').replace(/[-_,\/]/g, ' ').replace(/[^a-z0-9 ]/g, '');
  const t = s.split(/\s+/).filter(x => x);
  while (t.length > 1 && PROP_NAME_SUFFIX[t[t.length - 1]]) t.pop();
  return t.join(' ');
}
function propTranslit(s) {
  const pairs = [['yeg', 'eg'], ['iy', 'i'], ['ii', 'i'], ['yi', 'i'], ['ks', 'x'],
                 ['kh', 'h'], ['tch', 'ch'], ['ck', 'k'], ['y', 'i'], ['w', 'v']];
  for (const [a, b] of pairs) s = s.split(a).join(b);
  return s;
}
export function propResolveName(name, pool) {
  const k = propNameKey(name);
  if (!k) return null;
  const keyed = {}, keys = [];
  for (const p of pool) {
    const pk = propNameKey(p);
    if (!pk) continue;
    if (!keyed[pk]) { keyed[pk] = p; keys.push(pk); }
  }
  if (keyed[k]) return keyed[k];
  const kp = k.split(' '), first = kp[0], last = kp[kp.length - 1];
  const parts = x => { const p = x.split(' '); return [p[0], p[p.length - 1]]; };
  let c = keys.filter(pk => { const p = parts(pk); return p[1] === last && p[0][0] === first[0]; });
  if (c.length === 1) return keyed[c[0]];
  if (c.length > 1) return null;
  c = keys.filter(pk => parts(pk)[1] === last);
  if (c.length === 1) {
    const fb = parts(c[0])[0], ta = propTranslit(first), tb = propTranslit(fb);
    if (ta === tb || ta.indexOf(tb) === 0 || tb.indexOf(ta) === 0) return keyed[c[0]];
  }
  return null;
}

function* boxRows(summary) {
  for (const team of ((summary && summary.boxscore) || {}).players || []) {
    for (const sg of team.statistics || []) yield sg;
  }
}

function propBoxTarget(summary, playerName) {
  const pool = [];
  for (const sg of boxRows(summary)) {
    for (const a of sg.athletes || []) {
      if (a.didNotPlay) continue;                 // scratched: DNP, never a 0
      const nm = (a.athlete || {}).displayName || '';
      if (nm && pool.indexOf(nm) === -1) pool.push(nm);
    }
  }
  return propResolveName(playerName, pool);
}

function benchNotYetIn(summary, playerName) {
  const pool = [];
  for (const sg of boxRows(summary)) {
    for (const a of sg.athletes || []) {
      if (!a.didNotPlay) continue;
      if (!/coach/i.test(String(a.reason || ''))) continue;
      const nm = (a.athlete || {}).displayName || '';
      if (nm && pool.indexOf(nm) === -1) pool.push(nm);
    }
  }
  return propResolveName(playerName, pool) !== null;
}

function getSummedPlayerStat(summary, playerName, wantKeys) {
  const target = propBoxTarget(summary, playerName);
  if (target === null) return null;
  const found = {};
  let total = 0;
  for (const sg of boxRows(summary)) {
    const keys = sg.keys || [];
    for (const want of wantKeys) {
      if (found[want]) continue;
      const idx = keys.indexOf(want);
      if (idx === -1) continue;
      for (const a of sg.athletes || []) {
        if (((a.athlete || {}).displayName || '') !== target) continue;
        const v = parseFloat((a.stats || [])[idx]);
        if (!isNaN(v)) { total += v; found[want] = true; }
        break;
      }
    }
  }
  // He IS in the box but has no row in this stat's group (NFL lists a player
  // under "receiving" only once he has a target): a real 0, not a DNP.
  return total;
}

function getNbaPlayerStat(summary, playerName, statKey) {
  const target = propBoxTarget(summary, playerName);
  if (target === null) return null;
  for (const sg of boxRows(summary)) {
    const idx = (sg.keys || []).indexOf(statKey);
    if (idx === -1) continue;
    for (const a of sg.athletes || []) {
      if (((a.athlete || {}).displayName || '') === target) {
        const v = parseFloat((a.stats || [])[idx]);
        if (!isNaN(v)) return v;
      }
    }
  }
  return null;
}

const MLB_PITCHING_MARKERS = ['ERA', 'fullInnings.partInnings', 'earnedRuns'];
const MLB_K_KEYS = ['strikeouts', 'K', 'SO', 'Strikeouts'];
const isPitching = keys => MLB_PITCHING_MARKERS.some(mk => keys.indexOf(mk) !== -1);

function getMlbBatterAllStats(summary, name) {
  const target = propBoxTarget(summary, name);
  if (target === null) return null;
  for (const sg of boxRows(summary)) {
    const keys = sg.keys || [];
    if (keys.indexOf('hits') === -1 || isPitching(keys)) continue;
    for (const a of sg.athletes || []) {
      if (((a.athlete || {}).displayName || '') !== target) continue;
      const out = {};
      for (const k of ['hits', 'runs', 'homeRuns', 'rbi', 'doubles', 'triples', 'atBats']) {
        const i = keys.indexOf(k);
        if (i !== -1) { const v = parseFloat((a.stats || [])[i]); if (!isNaN(v)) out[k] = v; }
      }
      if (Object.keys(out).length) return out;
    }
  }
  return null;
}

function getMlbPitcherKs(summary, name) {
  const target = propBoxTarget(summary, name);
  if (target === null) return null;
  for (const sg of boxRows(summary)) {
    const keys = sg.keys || [];
    if (!isPitching(keys)) continue;
    const kKey = MLB_K_KEYS.find(k => keys.indexOf(k) !== -1);
    if (!kKey) continue;
    const idx = keys.indexOf(kKey);
    for (const a of sg.athletes || []) {
      if (((a.athlete || {}).displayName || '') === target) {
        const v = parseFloat((a.stats || [])[idx]);
        if (!isNaN(v)) return v;
      }
    }
  }
  return null;
}

export const PROP_STAT_KEY = {
  'Points Over': 'points', 'Rebounds Over': 'rebounds', 'Assists Over': 'assists',
  'Steals Over': 'steals', 'Blocks Over': 'blocks',
  'Threes Over': 'threePointFieldGoalsMade-threePointFieldGoalsAttempted',
};
export const PROP_STAT_KEY_BY_SPORT = {
  NHL: {
    'Goals Over': ['goals'], 'Assists Over': ['assists'], 'Points Over': ['goals', 'assists'],
    'Shots Over': ['shotsTotal'], 'Saves Over': ['saves'],
  },
  NFL: {
    'Passing Yards Over': ['passingYards'], 'Receptions Over': ['receptions'],
    'Receiving Yards Over': ['receivingYards'], 'Rushing Yards Over': ['rushingYards'],
    'Rush + Rec Yards Over': ['rushingYards', 'receivingYards'],
    'Interceptions Over': ['interceptions'],
    'Touchdowns Over': ['receivingTouchdowns', 'rushingTouchdowns',
                        'kickReturnTouchdowns', 'puntReturnTouchdowns'],
    'Passing TDs Over': ['passingTouchdowns'],
  },
};

// The player's current number for this prop, or null when he is not in the
// box score. Mirrors the stat lookup at the top of the PWA's renderPropLive.
export function propStat(summary, sport, player, propType) {
  const sportKeys = (PROP_STAT_KEY_BY_SPORT[sport] || {})[propType];
  if (sportKeys) return getSummedPlayerStat(summary, player, sportKeys);
  if (propType === 'Double Double') {
    let n = 0, any = false;
    for (const k of ['points', 'rebounds', 'assists', 'steals', 'blocks']) {
      const v = getNbaPlayerStat(summary, player, k);
      if (v !== null) { any = true; if (v >= 10) n++; }
    }
    return any ? n : null;
  }
  if (PROP_STAT_KEY[propType]) return getNbaPlayerStat(summary, player, PROP_STAT_KEY[propType]);
  if (propType === 'Strikeouts Over') return getMlbPitcherKs(summary, player);
  const bs = (propType === 'Hits Over' || propType === 'Hits Over (1+)' || propType === 'Total Bases Over' ||
              propType === 'HRR Over' || propType === 'Home Runs Over')
    ? getMlbBatterAllStats(summary, player) : null;
  if (!bs) return null;
  if (propType === 'Hits Over' || propType === 'Hits Over (1+)') return bs.hits || 0;
  if (propType === 'Home Runs Over') return bs.homeRuns || 0;
  if (propType === 'HRR Over') return (bs.hits || 0) + (bs.runs || 0) + (bs.rbi || 0);
  const h = bs.hits || 0, d = bs.doubles || 0, t = bs.triples || 0, hr = bs.homeRuns || 0;
  return (h - d - t - hr) + 2 * d + 3 * t + 4 * hr;    // total bases
}

// ─── Game state from an ESPN summary ─────────────────────────────────────────

export function gameFromSummary(summary) {
  const comp = (((summary || {}).header || {}).competitions || [])[0];
  if (!comp) return null;
  const st = comp.status || {};
  const type = st.type || {};
  const side = ha => (comp.competitors || []).find(c => c.homeAway === ha) || {};
  const h = side('home'), a = side('away');
  return {
    state:  type.state || 'pre',                       // pre | in | post
    name:   type.name || '',                           // STATUS_END_PERIOD, STATUS_HALFTIME ...
    detail: type.shortDetail || type.detail || '',
    period: Number(st.period || 0),
    clock:  String(st.displayClock || ''),
    home:   { abbr: (h.team || {}).abbreviation || 'HOME', score: parseInt(h.score || '0', 10) || 0 },
    away:   { abbr: (a.team || {}).abbreviation || 'AWAY', score: parseInt(a.score || '0', 10) || 0 },
  };
}

function scoreLine(g) {
  return `${g.away.abbr} ${g.away.score} – ${g.home.abbr} ${g.home.score}`;
}
function clockText(g) {
  if (g.state === 'post') return 'Final';
  return g.detail || '';
}
function clockSeconds(c) {
  const m = String(c || '').match(/^(\d+):(\d+)/);
  return m ? Number(m[1]) * 60 + Number(m[2]) : null;
}
// The stretch where a flip matters most: final quarter with under 5:00 left,
// or overtime. Only used for basketball (the only sport with debounced flips).
function isLate(g) {
  if (g.period > 4) return true;
  const s = clockSeconds(g.clock);
  return g.period === 4 && s !== null && s <= 300;
}

// Where a game bet stands right now. pickSide: 'home' | 'away'; market:
// 'Moneyline' | 'Spread' | 'Total' | 'Draw'; line: number (spread is the
// picked side's line; total is the total line); over: true/false for totals.
export function gradeGame(bet, g) {
  const hs = g.home.score, as = g.away.score;
  const mine = bet.pickSide === 'away' ? as : hs, theirs = bet.pickSide === 'away' ? hs : as;
  const m = String(bet.market || '').toLowerCase();
  if (m === 'total') {
    const tot = hs + as, line = Number(bet.line);
    if (bet.over) {
      if (tot > line) return { status: 'ahead', clinched: 'WON', text: `Over cashed — ${tot} total (line ${line})` };
      const need = Math.floor(line) + 1 - tot;
      return { status: 'behind', text: `${tot} total · Over needs ${need} more` };
    }
    if (tot > line) return { status: 'behind', clinched: 'LOST', text: `Under is gone — ${tot} total (line ${line})` };
    const room = Math.ceil(line) - 1 - tot;
    return { status: 'ahead', text: `${tot} total · Under has ${room} to spare` };
  }
  if (m === 'draw') {
    return hs === as ? { status: 'ahead', text: 'Level — the Draw wins if it ends like this' }
                     : { status: 'behind', text: 'Not level — the Draw needs an equaliser' };
  }
  if (m === 'spread') {
    const diff = mine - theirs + Number(bet.line);
    if (diff > 0) return { status: 'ahead', text: `Covering by ${fmt(diff)}` };
    if (diff < 0) return { status: 'behind', text: `Not covering — ${fmt(-diff)} short` };
    return { status: 'level', text: 'Right on the line' };
  }
  // Moneyline
  if (mine > theirs) return { status: 'ahead', text: `Leading by ${mine - theirs}` };
  if (mine < theirs) return { status: 'behind', text: `Trailing by ${theirs - mine}` };
  return { status: 'level', text: 'Tied' };
}
function fmt(x) { return Number.isInteger(x) ? String(x) : x.toFixed(1); }

export function finalResult(bet, g) {
  const r = gradeGame(bet, g);
  const m = String(bet.market || '').toLowerCase();
  if (m !== 'total' && r.status === 'level') {
    // A tied moneyline is a loss in soccer (the draw is its own market);
    // a spread exactly on a whole line is a push.
    return m === 'spread' ? 'PUSH' : 'LOST';
  }
  if (m === 'total' && Number(bet.line) === g.home.score + g.away.score) return 'PUSH';
  return r.status === 'ahead' ? 'WON' : 'LOST';
}

// ─── The step functions — pure: (bet, state, game, ...) → {state, msgs} ─────
//
// `st` is this bet's stored state ({} the first time). The return value's
// state replaces it; `msgs` are pushes to send to every phone tracking the bet.

export function stepProp(bet, st, g, stat, nowMs) {
  st = { ...(st || {}) };
  const msgs = [];
  if (st.done || !g) return { state: st, msgs };
  const rung = Number(bet.rung);
  const isNo = bet.side === 'No';
  const reversible = REVERSIBLE.test(bet.propType || '');
  const em = emojiFor(bet.path);
  const unit = statWord(bet);
  const label = bet.label || `${bet.player} ${isNo ? 'under ' + rung : rung + '+'} ${unit}`;
  const tag = `trk-${bet.key}`;
  const push = (title, body) => msgs.push({ title, body, tag });

  if (g.state === 'pre') {
    if (!st.phase) st.phase = 'pre';
    return { state: st, msgs };
  }

  if (g.state === 'in') {
    const cur = stat === null ? 0 : stat;
    if (!st.phase || st.phase === 'pre') {
      // First time we see this game live. Watching since before the start:
      // push the start, then fall through so an early stat is reported too.
      // Checked mid-game: start quietly from the current number so the first
      // push is a real change (and an already-decided prop stays quiet).
      const wasPre = st.phase === 'pre';
      st.phase = 'live';
      if (wasPre) {
        push(`${em} ${label}`, `Game started · ${scoreLine(g)}`);
        st.last = 0;
      } else {
        st.last = cur;
        if (!reversible && cur >= rung) st.done = true;
        return { state: st, msgs };
      }
    }
    if (cur === st.last) { delete st.down; return { state: st, msgs }; }
    // ⚠️ A LOWER number is almost always a stale copy of the box score (ESPN's
    // caches disagree for a minute) — Dec 12 2026: "4 rebounds" was followed
    // minutes later by "3 rebounds". Never push a drop. A real correction
    // (a stat taken back) is adopted silently once two reads in a row agree,
    // so the next real change still pushes. Yardage is exempt: it really
    // does go down.
    if (!reversible && cur < st.last) {
      if (st.down === cur) { st.last = cur; delete st.down; }
      else st.down = cur;
      return { state: st, msgs };
    }
    delete st.down;
    st.last = cur;
    const where = `${clockText(g)} · ${scoreLine(g)}`;
    if (!reversible && cur >= rung) {
      st.done = true;
      if (isNo) push(`❌ ${label} — LOST`, `${bet.player} reached ${cur} ${unit} · ${where}`);
      else      push(`✅ ${label} — HIT`,  `${bet.player} has ${cur} ${unit} · ${where}`);
      return { state: st, msgs };
    }
    if (reversible) {
      const over = cur >= rung;
      const state = isNo ? (over ? 'over the line for now — yards can still come back' : 'still under')
                         : (over ? 'over the line for now — yards can still drop' : `needs ${rung - cur} more`);
      push(`${em} ${label}`, `${cur} ${unit} · ${state} · ${where}`);
    } else if (isNo) {
      const left = rung - 1 - cur;
      push(`${em} ${label}`, `${cur} ${unit} · ${left === 0 ? 'one more and it is lost' : left + ' to spare'} · ${where}`);
    } else {
      push(`${em} ${label}`, `${cur} ${unit} · needs ${rung - cur} more · ${where}`);
    }
    return { state: st, msgs };
  }

  // Final
  st.done = true;
  if (stat === null) {
    push(`⚫ ${label} — DNP`, `${bet.player} has no line in the box score — the bet should be voided · Final ${scoreLine(g)}`);
    return { state: st, msgs };
  }
  const won = isNo ? stat < rung : stat >= rung;
  push(won ? `✅ ${label} — HIT` : `❌ ${label} — MISS`,
       `Final: ${stat} ${unit} · ${scoreLine(g)}`);
  return { state: st, msgs };
}

function statWord(bet) {
  if (bet.propType === 'Double Double') return 'categories in double digits';
  return String(bet.propType || '').replace(' Over (1+)', '').replace(' Over', '').toLowerCase();
}

export function stepGame(bet, st, g, nowMs) {
  st = { ...(st || {}) };
  const msgs = [];
  if (st.done || !g) return { state: st, msgs };
  const em = emojiFor(bet.path);
  const label = bet.label || bet.pick;
  const tag = `trk-${bet.key}`;
  const push = (title, body) => msgs.push({ title, body, tag });
  const everyScore = scoresAreEvents(bet.path);

  if (g.state === 'pre') {
    if (!st.phase) st.phase = 'pre';
    return { state: st, msgs };
  }

  const r = gradeGame(bet, g);
  const score = `${g.home.score}-${g.away.score}`;

  if (g.state === 'post') {
    st.done = true;
    const res = finalResult(bet, g);
    const icon = res === 'WON' ? '✅' : res === 'LOST' ? '❌' : '↩️';
    push(`${icon} ${label} — ${res}`, `Final: ${scoreLine(g)}`);
    return { state: st, msgs };
  }

  // Live
  if (!st.phase || st.phase === 'pre') {
    const wasPre = st.phase === 'pre';
    st.phase = 'live';
    st.status = r.status;
    if (wasPre) {
      // Watching since before the start: push it, then fall through so a
      // score in the first minute is reported as well.
      push(`${em} ${label}`, `Game started · ${scoreLine(g)}`);
      st.score = '0-0';
      // 0–0 says nothing: a favourite "is not covering" at tip-off. The first
      // real state is adopted silently below, so the first flip push is a
      // genuine change in the game, not the opening minute.
      st.status = null;
    } else {
      // Checked mid-game: start quietly from where the game is.
      st.score = score;
      if (/END_PERIOD|HALFTIME/.test(g.name)) st.breakPushed = g.period;
      if (r.clinched) st.done = true;
      return { state: st, msgs };
    }
  }

  // A total that is decided mid-game goes quiet after one push.
  if (r.clinched) {
    st.done = true;
    push(`${r.clinched === 'WON' ? '✅' : '❌'} ${label} — ${r.clinched}`, `${r.text} · ${clockText(g)} · ${scoreLine(g)}`);
    return { state: st, msgs };
  }

  if (everyScore) {
    // Same stale-copy guard as props: a score that goes DOWN is not pushed;
    // a real one (goal overturned on review) is adopted silently once two
    // reads in a row agree.
    const tot = x => String(x || '0-0').split('-').reduce((n, v) => n + (parseInt(v, 10) || 0), 0);
    if (st.score && tot(score) < tot(st.score)) {
      if (st.down === score) { st.score = score; st.status = r.status; delete st.down; }
      else st.down = score;
      return { state: st, msgs };
    }
    delete st.down;
    if (score !== st.score) {
      st.score = score;
      st.status = r.status;
      push(`${em} Score · ${label}`, `${scoreLine(g)} · ${clockText(g)} · ${r.text}`);
    }
    return { state: st, msgs };
  }

  // Basketball: end of quarter / half.
  const breakNow = /END_PERIOD|HALFTIME/.test(g.name);
  if (breakNow && st.breakPushed !== g.period) {
    st.breakPushed = g.period;
    st.status = r.status === 'level' ? st.status : r.status;
    delete st.cand;
    // End of the 4th (or of an overtime) with the score NOT tied is the end
    // of the game: the WON/LOST push follows within a minute, so this one
    // would only say the same thing twice. A tie means overtime is coming,
    // and that one is still worth a push.
    if (g.period >= 4 && g.home.score !== g.away.score) return { state: st, msgs };
    push(`⏱ ${clockText(g) || 'End of period'} · ${label}`, `${scoreLine(g)} · ${r.text}${paceText(bet, g)}`);
    return { state: st, msgs };
  }

  // Basketball: debounced, rate-limited flip. Totals do not flip — they are
  // only "on pace" until they clinch, which is handled above.
  if (String(bet.market).toLowerCase() === 'total' || r.status === 'level') {
    if (st.cand) delete st.cand;
    return { state: st, msgs };
  }
  if (r.status === st.status) {
    if (st.cand) delete st.cand;
    return { state: st, msgs };
  }
  // The opening six minutes only establish who is ahead — no flip pushes.
  const cs = clockSeconds(g.clock);
  const opening = g.period === 1 && cs !== null && cs > 360;
  if (opening || st.status === null || st.status === undefined || st.status === 'level') {
    st.status = r.status;          // first real state of the game: no push
    if (st.cand) delete st.cand;
    return { state: st, msgs };
  }
  if (!st.cand || st.cand.status !== r.status) {
    st.cand = { status: r.status, since: nowMs };
    return { state: st, msgs };
  }
  if (nowMs - st.cand.since < FLIP_CONFIRM_MS) return { state: st, msgs };
  const cooldown = isLate(g) ? FLIP_COOLDOWN_LATE_MS : FLIP_COOLDOWN_MS;
  st.status = r.status;
  delete st.cand;
  if (st.lastFlipAt && nowMs - st.lastFlipAt < cooldown) {
    // Too soon after the last flip push: take the new state silently. The
    // next quarter-end push reports where things stand.
    return { state: st, msgs };
  }
  st.lastFlipAt = nowMs;
  const head = r.status === 'ahead' ? '🔄 Now winning' : '🔄 Now losing';
  push(`${head} · ${label}`, `${r.text} · ${scoreLine(g)} · ${clockText(g)}`);
  return { state: st, msgs };
}

// "On pace for 228" in a basketball total at a quarter break.
function paceText(bet, g) {
  if (String(bet.market).toLowerCase() !== 'total' || !g.period) return '';
  const tot = g.home.score + g.away.score;
  const pace = Math.round(tot * 4 / Math.min(g.period, 4));
  return ` · on pace for ${pace} (line ${bet.line})`;
}

// ─── Storage + HTTP ─────────────────────────────────────────────────────────

function cleanBet(b) {
  const out = {};
  for (const k of ['key', 'kind', 'sport', 'path', 'eventId', 'commence', 'label', 'home', 'away',
                   'market', 'pick', 'pickSide', 'line', 'over',
                   'player', 'propType', 'side', 'rung', 'dedupeKey']) {
    if (b[k] !== undefined && b[k] !== null && b[k] !== '') out[k] = b[k];
  }
  if (typeof out.key !== 'string' || out.key.length > 300) return null;
  if (out.kind !== 'prop' && out.kind !== 'game') return null;
  if (typeof out.path !== 'string' || !/^[a-z0-9.\-]+\/[a-z0-9.\-]+$/i.test(out.path)) return null;
  if (out.eventId !== undefined && !/^\d{1,15}$/.test(String(out.eventId))) delete out.eventId;
  return out;
}

// POST /track  { endpoint, bets: [...] } — replaces this phone's whole list.
export async function handleTrack(req, env, subKey) {
  let body;
  try { body = await req.json(); } catch { return json('Bad JSON', 400); }
  if (!body || !body.endpoint || !Array.isArray(body.bets)) return json('Missing endpoint or bets', 400);
  const sk = await subKey(body.endpoint);
  // Only a phone that is subscribed can track — and therefore only a real
  // subscriber can make this worker do any work.
  if (!(await env.SUBSCRIPTIONS.get(sk))) return json('Subscription not found', 404);

  const bets = body.bets.slice(0, MAX_BETS_PER_DEVICE).map(cleanBet).filter(Boolean);
  const idxRaw = await env.PICKS_STORE.get(INDEX_KEY);
  const idx = idxRaw ? JSON.parse(idxRaw) : {};
  const now = Date.now();
  for (const k of Object.keys(idx)) if (idx[k] < now) delete idx[k];

  if (!bets.length) {
    await env.PICKS_STORE.delete(SEL_PREFIX + sk);
    if (idx[sk]) { delete idx[sk]; await env.PICKS_STORE.put(INDEX_KEY, JSON.stringify(idx)); }
    return json({ ok: true, tracking: 0 });
  }
  await env.PICKS_STORE.put(SEL_PREFIX + sk, JSON.stringify({ bets, updated: now }),
                            { expirationTtl: TRACK_TTL_S });
  const exp = now + TRACK_TTL_S * 1000;
  // Re-write the index only when this phone is new to it or its entry would
  // otherwise expire within a day — it is read every minute, written rarely.
  if (!idx[sk] || idx[sk] - now < 86400 * 1000) {
    idx[sk] = exp;
    await env.PICKS_STORE.put(INDEX_KEY, JSON.stringify(idx));
  }
  return json({ ok: true, tracking: bets.length });
}

function json(body, status = 200) {
  return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  });
}

// Every phone's checked bets: Map(betKey -> { bet, subs: [subKey] }).
export async function loadTracked(env) {
  const out = new Map();
  const idxRaw = await env.PICKS_STORE.get(INDEX_KEY);
  if (!idxRaw) return out;
  const idx = JSON.parse(idxRaw);
  const now = Date.now();
  for (const [sk, exp] of Object.entries(idx)) {
    if (exp < now) continue;
    const raw = await env.PICKS_STORE.get(SEL_PREFIX + sk);
    if (!raw) continue;
    for (const b of (JSON.parse(raw).bets || [])) {
      const e = out.get(b.key) || { bet: b, subs: [] };
      if (!e.bet.eventId && b.eventId) e.bet = b;     // prefer a copy that knows its game
      if (e.subs.indexOf(sk) === -1) e.subs.push(sk);
      out.set(b.key, e);
    }
  }
  return out;
}

// Phones that checked a given money-card pick — the regular broadcast skips
// them so they do not get the same start/final push twice.
export function subsTrackingPick(tracked, dedupeKey) {
  const s = new Set();
  for (const { bet, subs } of tracked.values()) {
    if (bet.dedupeKey && bet.dedupeKey === dedupeKey) subs.forEach(x => s.add(x));
  }
  return s;
}
export function pickDedupeKey(sport, home, away, betType, pick) {
  const n = x => String(x || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  return [String(sport || '').toUpperCase(), n(home), n(away), n(betType), n(pick)].join('|');
}

// One cron tick. `sendPush(subRecord, payload)` and `getSub(subKey)` are
// supplied by worker.js so this module never touches the crypto code.
export async function runTracking(env, tracked, sendPush, nowMs = Date.now()) {
  const stRaw = await env.PICKS_STORE.get(STATE_KEY);
  const stAll = stRaw ? JSON.parse(stRaw) : {};

  // ⚠️ CPU BUDGET (Dec 12 2026): the free Workers plan allows ~10ms of CPU per
  // run, and each ESPN summary is ~200KB of JSON (~1ms+ just to parse). With
  // five games live at once every run was killed ("exceededCpu") before it
  // saved anything — so the next minute redid the same work and was killed
  // again, and ALL pushes (tracked and regular) stopped. So: never fetch a
  // game whose tracked bets are all decided, and read at most
  // MAX_EVENTS_PER_RUN games per run, rotating through the rest.
  const active = [];
  for (const e of tracked.values()) {
    const t = Date.parse(e.bet.commence || '');
    if (!e.bet.eventId || isNaN(t)) continue;
    if (nowMs < t - ACTIVE_BEFORE_MS || nowMs > t + ACTIVE_AFTER_MS) continue;
    if (((stAll[e.bet.key] || {}).s || {}).done) continue;
    active.push(e);
  }
  if (!active.length) return 0;

  const evOrder = [];
  for (const e of active) {
    const sid = `${e.bet.path}|${e.bet.eventId}`;
    if (evOrder.indexOf(sid) === -1) evOrder.push(sid);
  }
  evOrder.sort();
  let pick = evOrder;
  if (evOrder.length > MAX_EVENTS_PER_RUN) {
    const off = Math.floor(nowMs / 60000) % evOrder.length;
    pick = [];
    for (let i = 0; i < MAX_EVENTS_PER_RUN; i++) pick.push(evOrder[(off + i) % evOrder.length]);
  }
  const thisRun = new Set(pick);
  const summaries = {};
  const outbox = [];
  let changed = false;

  for (const e of active) {
    const b = e.bet;
    const sid = `${b.path}|${b.eventId}`;
    if (!thisRun.has(sid)) continue;
    if (!(sid in summaries)) {
      try {
        const r = await fetch(`https://site.api.espn.com/apis/site/v2/sports/${b.path}/summary?event=${b.eventId}`,
                              { cf: { cacheTtl: 20 } });
        summaries[sid] = r.ok ? await r.json() : null;
      } catch { summaries[sid] = null; }
    }
    const summary = summaries[sid];
    const g = gameFromSummary(summary);
    if (!g) continue;
    const prev = (stAll[b.key] || {}).s || {};
    if (prev.done) continue;

    let res;
    if (b.kind === 'prop') {
      let stat = propStat(summary, String(b.sport || '').toUpperCase(), b.player, b.propType);
      if (stat === null && g.state === 'in' && benchNotYetIn(summary, b.player)) stat = 0;
      if (stat === null && g.state === 'post' && /^football\//.test(b.path) &&
          await dressedWithZero(summary, b.player, b.path)) stat = 0;
      res = stepProp(b, prev, g, stat, nowMs);
    } else {
      res = stepGame(b, prev, g, nowMs);
    }
    if (JSON.stringify(res.state) !== JSON.stringify(prev)) {
      stAll[b.key] = { s: res.state, ts: nowMs };
      changed = true;
    }
    for (const m of res.msgs) outbox.push({ msg: m, subs: e.subs });
  }

  if (!changed) return 0;
  for (const k of Object.keys(stAll)) if (nowMs - (stAll[k].ts || 0) > STATE_KEEP_MS) delete stAll[k];
  try {
    await env.PICKS_STORE.put(STATE_KEY, JSON.stringify(stAll), { expirationTtl: 3 * 86400 });
  } catch (err) {
    // Not recorded = not sent. Next tick recomputes the same events and tries
    // again, so a transient failure only delays a push; a used-up write quota
    // makes tracking quiet instead of repeating the same push every minute.
    console.log(`tracking: state write failed, holding ${outbox.length} pushes: ${err}`);
    return 0;
  }

  const subCache = {};
  let sent = 0;
  for (const { msg, subs } of outbox) {
    for (const sk of subs) {
      if (!(sk in subCache)) {
        const raw = await env.SUBSCRIPTIONS.get(sk);
        subCache[sk] = raw ? JSON.parse(raw) : null;
      }
      if (!subCache[sk]) continue;
      if (await sendPush(subCache[sk], { title: msg.title, body: msg.body, tag: msg.tag, url: '/' })) sent++;
    }
  }
  console.log(`tracking: ${active.length} active bets, ${outbox.length} events, ${sent} pushes`);
  return sent;
}

// NFL box scores list only players who recorded something. At the final, a
// player missing from the box is a real 0 only when both teams' inactive lists
// are published, he is not on them, and he is on one of the two rosters —
// same rule as the PWA's dressedWithZero. Anything unclear stays DNP.
async function dressedWithZero(summary, player, path) {
  const teams = ((summary.boxscore || {}).players || []);
  if (!teams.length) return false;
  const inactive = [];
  let published = 0;
  for (const blk of summary.injuries || []) {
    let has = false;
    for (const inj of blk.injuries || []) {
      const fs = ((inj.details || {}).fantasyStatus || {});
      const ina = String(fs.abbreviation || '').toUpperCase() === 'INACTIVE';
      const out = String(inj.status || '').toLowerCase() === 'out';
      if (ina) has = true;
      if (ina || out) { const nm = (inj.athlete || {}).displayName; if (nm) inactive.push(nm); }
    }
    if (has) published++;
  }
  if (published < teams.length) return false;
  if (propResolveName(player, inactive) !== null) return false;
  const roster = [];
  for (const t of teams) {
    const tid = (t.team || {}).id;
    if (!tid) return false;
    try {
      const r = await fetch(`https://site.api.espn.com/apis/site/v2/sports/${path}/teams/${tid}/roster`,
                            { cf: { cacheTtl: 3600 } });
      if (!r.ok) return false;
      const d = await r.json();
      for (const grp of d.athletes || []) {
        if (!/^(offense|defense|specialteam)$/i.test(String(grp.position || ''))) continue;
        for (const a of grp.items || []) { const nm = a.displayName || a.fullName; if (nm) roster.push(nm); }
      }
    } catch { return false; }
  }
  return propResolveName(player, roster) !== null;
}
