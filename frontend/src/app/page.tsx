import Link from "next/link";
import { Aperture, ArrowRight, Check, ChevronDown, ShieldCheck, X } from "lucide-react";
import { SceneLoader } from "@/components/landing/SceneLoader";
import { Counter, Reveal, ScrollLine, SplitWords, Tilt } from "@/components/landing/Motion";
import { ThemeToggle } from "@/components/shared/ThemeToggle";

/**
 * Landing page.
 *
 * Written and laid out like a page somebody wrote about a product they run,
 * not a template: one plain claim, the real thing the customer receives (the
 * 2am message), what one night looks like, then the practical questions a
 * facilities manager asks, in the order they ask them. No feature grid, no
 * numbered step cards, no stock footage, no logo wall of customers we do not
 * have.
 *
 * Colours are the app's own (V2 workspace): gold for what you press and what
 * the system flags, mint for "handled", everything else greys on charcoal #0a0a0a, or on pure white in light mode
 * Every claim on this page has to be true of the shipped product. If a
 * feature changes, change the sentence.
 *
 * Behind the copy sits one fixed 3D scene (components/landing/NightScene):
 * the building at night, its cameras, the box, and the rare event package
 * rising out. Scrolling flies the camera through it; sections are glass so
 * the scene stays visible.
 */

const GOLD = "var(--l-gold)";
const MINT = "var(--l-mint)";
const EDGE = "var(--l-edge)";
const QUIET = "var(--l-quiet)";
const DIM = "var(--l-dim)";
const PANEL = "var(--l-panel)";
const BODY = "var(--l-body)";


export default function LandingPage() {
  return (
    <div className="nw-land relative min-h-screen bg-[var(--l-bg)] text-[var(--l-fg)] font-sans antialiased selection:bg-[#ffca64]/30">
      <SceneLoader />
      <div aria-hidden className="nw-scrim pointer-events-none fixed inset-0 z-0 hidden lg:block" />
      <div className="relative z-10">
      <Nav />
      <main>
        <Hero />
        <Numbers />
        <OneNight />
        <WhatLeaves />
        <Install />
        <WontDo />
        <Pilot />
      </main>
      <Footer />
      </div>
    </div>
  );
}

function Brand() {
  return (
    <span className="inline-flex items-center gap-2.5 font-heading text-[19px] font-bold tracking-[-0.03em]">
      <Aperture size={22} style={{ color: GOLD }} aria-hidden />
      Nightwatch
    </span>
  );
}

function PrimaryLink({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <Link href={href} className="lp-btn lp-btn-gold">
      {children}
    </Link>
  );
}

/* --------------------------------------------------------------------- nav */

function Nav() {
  return (
    <header className="nw-glass sticky top-0 z-30 border-b" style={{ borderColor: EDGE }}>
      <div className="mx-auto flex h-16 max-w-[1120px] items-center justify-between px-6">
        <Link href="/" aria-label="Nightwatch home">
          <Brand />
        </Link>
        <nav className="flex items-center gap-6 text-[14px]" style={{ color: QUIET }}>
          <a href="#night" className="hidden hover:text-[var(--l-fg)] md:inline">A night</a>
          <a href="#security" className="hidden hover:text-[var(--l-fg)] md:inline">Security</a>
          <a href="#install" className="hidden hover:text-[var(--l-fg)] md:inline">Installing</a>
          <Link href="/login" className="lp-btn lp-btn-glass lp-btn-sm">Sign in</Link>
          <ThemeToggle />
        </nav>
      </div>
    </header>
  );
}

/* -------------------------------------------------------------------- hero */

function Hero() {
  return (
    <section className="relative mx-auto grid min-h-[calc(100svh-4rem)] max-w-[1120px] gap-14 px-6 pb-24 pt-16 lg:grid-cols-[1.15fr_0.85fr] lg:items-center">
      <div>
        <Reveal>
          <p className="mb-6 inline-flex items-center gap-2 rounded-full border px-3 py-1 font-mono text-[12px]" style={{ borderColor: "var(--l-line)", color: MINT }}>
            <span className="relative flex h-2 w-2">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[var(--l-mint)] opacity-60" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-[var(--l-mint)]" />
            </span>
            on watch · every camera, all night
          </p>
        </Reveal>
        <h1 className="font-heading text-[42px] font-bold leading-[1.04] tracking-[-0.035em] sm:text-[62px]">
          <SplitWords text="Somebody should be watching the cameras at" />
          <SplitWords text="2am." className="nw-shimmer" />
        </h1>
        <Reveal delay={350}>
        <p className="mt-6 max-w-[34rem] text-[17px] leading-[1.65]" style={{ color: QUIET }}>
          Nightwatch turns the cameras you already have into a night shift that never blinks. A small
          box on your network watches every feed at once, tells people from cats and headlights, and
          messages the right person with a photo the moment something needs one. If nobody answers,
          it keeps going up the list until someone does.
        </p>
        </Reveal>
        <Reveal delay={500}>
        <div className="mt-9 flex flex-wrap items-center gap-5">
          <PrimaryLink href="/login">
            Book a pilot <ArrowRight size={16} aria-hidden />
          </PrimaryLink>
          <a href="#night" className="lp-btn lp-btn-glass">
            What a night looks like
          </a>
        </div>
        <p className="mt-10 text-[13px]" style={{ color: DIM }}>
          Works with CP Plus, Hikvision, Dahua, Uniview, Axis, TP-Link VIGI, and anything else that speaks RTSP.
        </p>
        </Reveal>
      </div>
      <Reveal from="zoom" delay={250}>
        <Tilt className="mx-auto w-full max-w-[340px] lg:mx-0 lg:ml-auto">
          <Phone />
        </Tilt>
      </Reveal>
      <a href="#numbers" aria-label="Scroll down" className="nw-scrollcue absolute bottom-6 left-1/2 hidden -translate-x-1/2 lg:block" style={{ color: QUIET }}>
        <ChevronDown size={22} />
      </a>
    </section>
  );
}

/** The thing a customer actually gets: one message, three buttons. */
function Phone() {
  return (
    <div className="nw-dark-vars w-full">
      <div className="rounded-[34px] border p-2.5 shadow-[0_40px_100px_-30px_rgba(0,0,0,0.9),0_0_60px_-20px_rgba(255,202,100,0.25)]" style={{ borderColor: "#2a2a2a", background: "#0d0d0d" }}>
        <div className="overflow-hidden rounded-[26px]" style={{ background: "#141414" }}>
          <div className="flex items-center justify-between px-5 pb-2 pt-3 text-[12px] font-medium" style={{ color: QUIET }}>
            <span className="font-mono">02:47</span>
            <span>Nightwatch</span>
          </div>
          <div className="space-y-3 px-3.5 pb-5 pt-2">
            <p className="text-center text-[11px]" style={{ color: DIM }}>Today</p>
            <div className="max-w-[92%] rounded-2xl rounded-tl-md p-2" style={{ background: "#1f1f1f" }}>
              <SnapshotSketch />
              <div className="px-1.5 pb-1 pt-2.5 text-[13.5px] leading-[1.5]">
                <p>
                  <span className="font-semibold">Service corridor</span> · CAM-03
                </p>
                <p className="mt-1" style={{ color: "#d4d4d4" }}>
                  Person stopped at the roller shutter. Nobody is rostered here until 06:00.
                </p>
              </div>
              <div className="mt-2 grid grid-cols-3 gap-1 border-t pt-2 text-center text-[12px] font-semibold" style={{ borderColor: "#2e2e2e", color: GOLD }}>
                <span className="py-1">Acknowledge</span>
                <span className="py-1">False alarm</span>
                <span className="py-1">Sound siren</span>
              </div>
            </div>
            <div className="ml-auto max-w-[70%] rounded-2xl rounded-tr-md px-3.5 py-2 text-[13px]" style={{ background: "#2a2416", color: "#f3e3bd" }}>
              On my way, call the guard at gate 2
            </div>
            <p className="text-right text-[11px]" style={{ color: MINT }}>
              Acknowledged 02:49
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

/** A drawn night frame (no stock photo): corridor, shutter, one figure, one box. */
function SnapshotSketch() {
  return (
    <svg viewBox="0 0 300 168" className="block w-full rounded-xl" role="img" aria-label="Snapshot: a person in a dim corridor, outlined by a detection box">
      <defs>
        <radialGradient id="lamp" cx="0.62" cy="0.18" r="0.7">
          <stop offset="0" stopColor="#3c3a33" />
          <stop offset="1" stopColor="#101317" />
        </radialGradient>
      </defs>
      <rect width="300" height="168" fill="url(#lamp)" />
      <path d="M0 168 L95 92 L205 92 L300 168 Z" fill="#171a1e" />
      <rect x="95" y="38" width="110" height="54" fill="#1d2126" />
      {Array.from({ length: 9 }, (_, i) => (
        <line key={i} x1="97" x2="203" y1={42 + i * 5.6} y2={42 + i * 5.6} stroke="#2a2f36" strokeWidth="1.4" />
      ))}
      <g fill="#07090b">
        <circle cx="171" cy="70" r="6.5" />
        <path d="M162 80 Q171 74 180 80 L182 112 L176 112 L175 130 L167 130 L166 112 L160 112 Z" />
      </g>
      <rect x="152" y="58" width="38" height="78" fill="none" stroke="#ffca64" strokeWidth="1.6" />
      <rect x="152" y="47" width="58" height="11" fill="#ffca64" />
      <text x="154.5" y="55.5" fontSize="7.5" fontFamily="ui-monospace, monospace" fill="#1a1408">person 0.94</text>
      <text x="8" y="160" fontSize="8" fontFamily="ui-monospace, monospace" fill="#8a94a1">CAM-03  02:47:06</text>
    </svg>
  );
}

/* ----------------------------------------------------------------- numbers */

const NUMBERS: { n: number; suffix: string; label: string }[] = [
  { n: 24, suffix: "/7", label: "every camera watched at once, no screens to stare at" },
  { n: 5, suffix: " min", label: "before a box that goes silent is flagged and you are told" },
  { n: 0, suffix: "", label: "ports to open on your firewall" },
  { n: 30, suffix: " days", label: "pilot on the cameras you already own" },
];

function Numbers() {
  return (
    <section id="numbers" className="border-t" style={{ borderColor: EDGE }}>
      <div className="mx-auto grid max-w-[1120px] grid-cols-2 gap-px px-6 py-20 md:grid-cols-4">
        {NUMBERS.map((x, i) => (
          <Reveal key={x.label} delay={i * 120}>
            <div className="px-2 py-4">
              <Counter to={x.n} suffix={x.suffix} className="font-heading text-[44px] font-bold tabular-nums tracking-[-0.04em] sm:text-[56px]" />
              <p className="mt-1 max-w-[14rem] text-[13.5px] leading-[1.5]" style={{ color: QUIET }}>{x.label}</p>
            </div>
          </Reveal>
        ))}
      </div>
    </section>
  );
}

/* --------------------------------------------------------------- one night */

const LOG: { t: string; text: string; note?: string; tone?: "gold" | "mint" }[] = [
  { t: "21:40", text: "Tills locked. The box is already watching 24 cameras across two floors." },
  { t: "23:12", text: "A cat crosses the loading bay. Recorded as an animal, nobody is woken up." },
  { t: "01:05", text: "Car park level 2: someone lingering between parked cars. Logged and shown on the dashboard, but under this site's rules it isn't worth waking anyone for." },
  { t: "02:47", text: "Person at the roller shutter in the service corridor, where no one is rostered until six.", note: "Message to the duty manager", tone: "gold" },
  { t: "02:49", text: "Acknowledged straight from the message. Had nobody answered, it would have gone to the security head next, then the GM.", note: "Handled", tone: "mint" },
  { t: "07:00", text: "Morning recap on WhatsApp before the day shift arrives: one person at the shutter, handled at 02:49, a quiet car park, otherwise nothing." },
];

function OneNight() {
  return (
    <section id="night" className="nw-glass border-t" style={{ borderColor: EDGE }}>
      <div className="mx-auto grid max-w-[1120px] gap-12 px-6 py-24 lg:grid-cols-[0.8fr_1.2fr]">
        <Reveal className="lg:sticky lg:top-28 lg:self-start">
          <h2 className="font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em]">One night at a shopping centre</h2>
          <p className="mt-4 max-w-sm text-[16px] leading-[1.65]" style={{ color: QUIET }}>
            Most of what cameras see at night is nothing. The useful part is knowing which two
            minutes out of nine hours someone should have looked at.
          </p>
        </Reveal>
        <ScrollLine>
        <ol className="relative">
          {LOG.map((e) => (
            <li key={e.t} data-step className="group relative grid grid-cols-[64px_1fr] gap-5 border-b py-6 first:pt-0 last:border-b-0" style={{ borderColor: EDGE }}>
              <span aria-hidden className="nw-dot absolute -left-[30px] top-[30px] h-[9px] w-[9px] rounded-full border group-first:top-[6px]" style={{ borderColor: e.tone === "gold" ? GOLD : MINT, color: e.tone === "gold" ? GOLD : MINT }} />
              <time className="pt-[3px] font-mono text-[13px] tabular-nums" style={{ color: e.tone === "gold" ? GOLD : e.tone === "mint" ? MINT : DIM }}>
                {e.t}
              </time>
              <div>
                {e.note && (
                  <p className="mb-1 text-[12.5px] font-semibold" style={{ color: e.tone === "gold" ? GOLD : MINT }}>
                    {e.note}
                  </p>
                )}
                <p className="text-[16px] leading-[1.6]" style={{ color: e.tone ? "var(--l-fg)" : BODY }}>
                  {e.text}
                </p>
              </div>
            </li>
          ))}
        </ol>
        </ScrollLine>
      </div>
    </section>
  );
}

/* ------------------------------------------------------ system + security */

const UPGRADE: [string, string][] = [
  ["Every camera, watched", "Thirty feeds on an NVR nobody looks at become thirty feeds that are actually watched, all night, by something that doesn't get tired or distracted."],
  ["The right person, fast", "A photo, a one-line note and three buttons: acknowledge, false alarm, sound the siren. By phone call, SMS, WhatsApp or email, as each rule says."],
  ["Nobody answers? It escalates", "Unacknowledged alerts climb a ladder you set: duty manager, then security head, then the GM. Nothing waits silently in an inbox."],
  ["Fewer 3am false alarms", "Before it rings a phone or sounds a siren it takes a second look at the photo, and holds back if the answer is no. Every rule shows its own false-alarm rate."],
  ["Sirens and lights on cue", "Switch a siren or strobe on your premises from the alert itself, or automatically from a rule."],
  ["A recap every morning", "What happened overnight, what was handled and by whom, on WhatsApp before the day shift arrives."],
];

const SECURITY: [string, string][] = [
  ["Nothing to open", "The box only makes outgoing connections. No port forwarding, no VPN, no firewall changes, nothing for anyone to scan for."],
  ["Locked to your account", "A box joins with a one-time code, then carries its own key bound to that device and your account. It only ever sees, and reports on, its own cameras."],
  ["No standing keys on site", "The NVR password typed during setup is held for two minutes, never logged, then deleted. The box never holds a long-lived cloud key; it is handed short-lived ones as it needs them."],
  ["Sign-ins that can't be borrowed", "Sessions are encrypted and bound to the device that signed in, expire on their own, and lock after repeated wrong passwords."],
  ["Your data, walled off", "Every customer's records are separated in the database itself, not just in the app, and staff only see the sites they are given."],
  ["Everything on the record", "Who acknowledged what, when, and what they wrote. Every action leaves a trail you can hand to an insurer or the police."],
];

const WORRIES: [string, string][] = [
  ["Is it even working?", "If a box goes quiet, or the PC it runs on goes to sleep, you are told within minutes, with how many cameras are affected and whether they are still covered."],
  ["What if the internet drops?", "The box keeps watching and keeps every event on its own disk, then sends them all when the line comes back. Nothing is lost."],
  ["What if a box fails?", "On a site with more than one box, cameras move to a healthy one on their own, and you hear about it."],
  ["Will it wake me for nothing?", "Test any new rule silently for a week first. It shows what would have fired before it ever messages anyone."],
];

function WhatLeaves() {
  return (
    <>
      <section id="upgrade" className="mx-auto max-w-[1120px] px-6 py-32">
        <Reveal>
          <p className="font-mono text-[12.5px]" style={{ color: GOLD }}>Your system, upgraded</p>
          <h2 className="mt-3 max-w-2xl font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em] sm:text-[40px]">
            Keep your cameras. Get a security team on top of them.
          </h2>
          <p className="mt-4 max-w-[38rem] text-[16px] leading-[1.65]" style={{ color: QUIET }}>
            No new cameras, no new cabling, no rip-and-replace. Nightwatch plugs into the NVR you already
            run and adds the part that was always missing: someone paying attention.
          </p>
        </Reveal>
        <div className="mt-12 grid gap-5 sm:grid-cols-2 lg:grid-cols-3">
          {UPGRADE.map(([k, v], i) => (
            <Reveal key={k} from="zoom" delay={(i % 3) * 110}>
              <div className="nw-glass nw-card3d h-full rounded-xl border p-6" style={{ borderColor: EDGE }}>
                <h3 className="text-[15.5px] font-semibold">{k}</h3>
                <p className="mt-2.5 text-[14.5px] leading-[1.6]" style={{ color: BODY }}>{v}</p>
              </div>
            </Reveal>
          ))}
        </div>
      </section>

      <section id="security" className="nw-glass border-t" style={{ borderColor: EDGE }}>
        <div className="mx-auto grid max-w-[1120px] gap-12 px-6 py-28 lg:grid-cols-[0.8fr_1.2fr]">
          <Reveal className="lg:sticky lg:top-28 lg:self-start">
            <p className="font-mono text-[12.5px]" style={{ color: MINT }}>Security</p>
            <h2 className="mt-3 font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em]">
              Security you never have to manage
            </h2>
            <p className="mt-4 max-w-sm text-[16px] leading-[1.65]" style={{ color: QUIET }}>
              A security product shouldn&apos;t be the weakest thing on your network. Nightwatch is built
              so there is nothing for you to configure, patch around or remember.
            </p>
          </Reveal>
          <div className="grid gap-px overflow-hidden rounded-xl border sm:grid-cols-2" style={{ borderColor: EDGE, background: EDGE }}>
            {SECURITY.map(([k, v], i) => (
              <Reveal key={k} delay={i * 70}>
                <div className="h-full p-6" style={{ background: "var(--l-bg)" }}>
                  <h3 className="flex items-center gap-2.5 text-[15px] font-semibold">
                    <ShieldCheck size={16} style={{ color: MINT }} aria-hidden />
                    {k}
                  </h3>
                  <p className="mt-2.5 text-[14.5px] leading-[1.6]" style={{ color: BODY }}>{v}</p>
                </div>
              </Reveal>
            ))}
          </div>
        </div>
      </section>

      <section id="worry-free" className="mx-auto max-w-[1120px] px-6 py-32">
        <Reveal>
          <p className="font-mono text-[12.5px]" style={{ color: GOLD }}>Worry-free</p>
          <h2 className="mt-3 max-w-2xl font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em] sm:text-[40px]">
            The questions you stop asking yourself
          </h2>
        </Reveal>
        <div className="mt-12 grid gap-5 md:grid-cols-2">
          {WORRIES.map(([k, v], i) => (
            <Reveal key={k} from={i % 2 ? "right" : "left"} delay={i * 90}>
              <div className="nw-glass nw-card3d flex h-full gap-4 rounded-xl border p-6" style={{ borderColor: EDGE }}>
                <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-full border" style={{ borderColor: EDGE, color: MINT }}>
                  <Check size={16} aria-hidden />
                </span>
                <div>
                  <h3 className="text-[16px] font-semibold">{k}</h3>
                  <p className="mt-2 text-[14.5px] leading-[1.6]" style={{ color: BODY }}>{v}</p>
                </div>
              </div>
            </Reveal>
          ))}
        </div>
      </section>
    </>
  );
}

/* ---------------------------------------------------------------- install */

const SPEC: [string, string][] = [
  ["The box", "A Raspberry Pi 5, a NAS that runs Docker, or any small Linux PC you already have."],
  ["Cameras", "Found on the network automatically. You tick the ones you want, enter the NVR password once, and it checks each feed actually shows a picture."],
  ["Pairing", "The box shows a six-digit code and a QR code. Scan it with your phone while signed in, and the box joins your account."],
  ["Zones and rules", "Draw the areas that matter on each camera and say who hears about what. Test a rule silently for a week before it goes live."],
  ["Before you leave", "A test message to every contact, then someone walks past a camera and you watch the alert arrive."],
];

function Install() {
  return (
    <section id="install" className="nw-glass border-t" style={{ borderColor: EDGE }}>
      <div className="mx-auto max-w-[1120px] px-6 py-24">
        <div className="grid gap-12 lg:grid-cols-[0.8fr_1.2fr]">
          <Reveal>
            <h2 className="font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em]">Installing it takes an afternoon</h2>
            <p className="mt-4 max-w-sm text-[16px] leading-[1.65]" style={{ color: QUIET }}>
              Usually by whoever looks after the building, not an integrator. You keep your cameras, your NVR and your cabling.
            </p>
          </Reveal>
          <dl>
            {SPEC.map(([k, v], i) => (
              <Reveal key={k} delay={i * 90} from="right">
              <div className="grid gap-2 border-t py-5 sm:grid-cols-[150px_1fr] sm:gap-6" style={{ borderColor: EDGE }}>
                <dt className="flex items-center gap-3 text-[14px] font-semibold">
                  <span className="font-mono text-[12px]" style={{ color: GOLD }}>0{i + 1}</span>
                  {k}
                </dt>
                <dd className="text-[15px] leading-[1.6]" style={{ color: BODY }}>{v}</dd>
              </div>
              </Reveal>
            ))}
          </dl>
        </div>
      </div>
    </section>
  );
}

/* ---------------------------------------------------------------- won't do */

const DOES: string[] = [
  "Tells people, vehicles and animals apart, and knows which zones matter at which hours",
  "Keeps every “false alarm” tap, and shows you the false-alarm rate of each rule",
  "Takes a second look at the photo before ringing a phone or sounding a siren, and holds back if the answer is no",
  "Answers questions about the record: “anything near the food court between 9 and 11?”",
];

const DOESNT: string[] = [
  "Recognise faces. There is no face database and no way to build one",
  "Change your alert rules on its own. It suggests; a person approves",
  "Leave a door open: nothing on your network accepts connections from outside",
];

function WontDo() {
  return (
    <section className="border-t" style={{ borderColor: EDGE }}>
      <div className="mx-auto max-w-[1120px] px-6 py-32">
        <Reveal>
        <h2 className="font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em]">What it does, and what it won&apos;t</h2>
        </Reveal>
        <div className="mt-10 grid gap-6 md:grid-cols-2">
          <Reveal from="zoom">
          <ul className="nw-glass nw-card3d h-full space-y-4 rounded-xl border p-7" style={{ borderColor: EDGE }}>
            {DOES.map((d) => (
              <li key={d} className="flex gap-3 text-[15.5px] leading-[1.55]" style={{ color: BODY }}>
                <Check size={17} className="mt-[3px] shrink-0" style={{ color: MINT }} aria-hidden />
                {d}
              </li>
            ))}
          </ul>
          </Reveal>
          <Reveal from="zoom" delay={150}>
          <ul className="nw-glass nw-card3d h-full space-y-4 rounded-xl border p-7" style={{ borderColor: EDGE }}>
            {DOESNT.map((d) => (
              <li key={d} className="flex gap-3 text-[15.5px] leading-[1.55]" style={{ color: BODY }}>
                <X size={17} className="mt-[3px] shrink-0" style={{ color: DIM }} aria-hidden />
                <span>
                  <span className="sr-only">Won&apos;t </span>
                  {d}
                </span>
              </li>
            ))}
          </ul>
          </Reveal>
        </div>
        <Reveal>
        <p className="mt-12 max-w-[46rem] border-l-2 pl-5 text-[14.5px] leading-[1.65]" style={{ borderColor: EDGE, color: QUIET }}>
          Two things are early, and labelled that way in the app: spotting someone who may be lying
          on the floor, and crowd counts. Matching people across cameras is off unless an owner turns
          it on; it compares what people are wearing, not faces, so two people in the same uniform
          can look alike to it, and it says so next to every match.
        </p>
        </Reveal>
      </div>
    </section>
  );
}

/* ------------------------------------------------------------------ pilot */

function Pilot() {
  return (
    <section className="nw-glass border-t" style={{ borderColor: EDGE }}>
      <div className="mx-auto flex min-h-[70svh] max-w-[1120px] flex-col justify-center gap-8 px-6 py-32 md:flex-row md:items-end md:justify-between">
        <Reveal>
          <h2 className="max-w-xl font-heading text-[32px] font-bold leading-[1.1] tracking-[-0.03em]">
            Start with the part of the building that worries you most.
          </h2>
          <p className="mt-4 max-w-[34rem] text-[16px] leading-[1.65]" style={{ color: QUIET }}>
            A pilot is twelve cameras for thirty days. Before it starts, you decide what a pass looks like.
          </p>
        </Reveal>
        <Reveal delay={200} className="shrink-0">
          <PrimaryLink href="/login">
            Book a pilot <ArrowRight size={16} aria-hidden />
          </PrimaryLink>
        </Reveal>
      </div>
    </section>
  );
}

/* ----------------------------------------------------------------- footer */

function Footer() {
  return (
    <footer className="border-t" style={{ borderColor: EDGE, background: PANEL }}>
      <div className="mx-auto flex max-w-[1120px] flex-col gap-6 px-6 py-10 text-[13.5px] sm:flex-row sm:items-center sm:justify-between" style={{ color: DIM }}>
        <div className="flex items-center gap-4">
          <Brand />
          <span>© 2026</span>
        </div>
        <nav className="flex flex-wrap gap-x-6 gap-y-2">
          <a href="#night" className="hover:text-[var(--l-fg)]">A night</a>
          <a href="#security" className="hover:text-[var(--l-fg)]">Security</a>
          <a href="#install" className="hover:text-[var(--l-fg)]">Installing</a>
          <Link href="/app/cameras/connect" className="hover:text-[var(--l-fg)]">Connect a box</Link>
          <Link href="/login" className="hover:text-[var(--l-fg)]">Sign in</Link>
        </nav>
      </div>
    </footer>
  );
}
