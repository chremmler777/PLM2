/**
 * "How it works" on the project LOP page: the Project Manager's weekly
 * routine in a few steps, what the colours and numbers mean, and what a
 * responsible has to do. Plain text in a dialog; no data, no writes.
 */
import { useState, type ReactNode } from 'react'
import { CircleHelp } from 'lucide-react'
import Dialog from '../common/Dialog'
import { btnBase, btnSizes } from '../common/buttonStyles'
import { DEFAULT_STALE_DAYS } from '../../lib/lop'
import toolbarPng from './help/toolbar.png'
import pdbPng from './help/pdb.png'
import flagPng from './help/flag.png'
import meetingPng from './help/meeting.png'

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mb-4 last:mb-0">
      <h3 className="mb-1.5 text-sm font-semibold text-slate-100">{title}</h3>
      {children}
    </section>
  )
}

/** A screenshot with example data, as wide as the text (never wider than its own pixels). */
function Shot({ src, alt, caption, width }: { src: string; alt: string; caption: string; width: number }) {
  return (
    <figure className="my-2">
      <img src={src} alt={alt} width={width} loading="lazy"
        className="h-auto max-w-full rounded border border-slate-600" />
      <figcaption className="mt-1 text-[11px] text-slate-400">{caption}</figcaption>
    </figure>
  )
}

const B = ({ children }: { children: ReactNode }) => <strong className="font-semibold text-slate-100">{children}</strong>
const list = 'list-decimal space-y-1.5 pl-5 text-sm text-slate-300'
const bullets = 'list-disc space-y-1.5 pl-5 text-sm text-slate-300'

export function LopHelpContent() {
  return (
    <div data-testid="lop-help">
      <Section title="What this list is for">
        <p className="text-sm text-slate-300">
          One list of open points per project. Every point has a department, one responsible person from the
          project team and a due date. You run it once a week; what does not move for two meetings goes to Cody.
        </p>
      </Section>

      <Section title="Project Manager: set the list up">
        <ol className={list}>
          <li><B>+ Task</B>: write the task, pick the department and the due date. The project-team member of that
            department becomes responsible. A department nobody is named for comes to you. <B>Responsible</B> is the
            main owner: the task counts for that person and their department. <B>Additional owners</B> see the task as
            theirs too and can report it done. <B>Articles and equipment</B> links the
            task to an article, tool, gauge, EOAT or assembly equipment of the project in PLM; the filter next to
            Source then shows everything for it. Tool topics from a sampling stay in PDB. Keep the task to
            one line; goal and steps go into <B>Details</B>. Drop files (drawing, photo, a mail saved as .msg) onto
            the form or onto the open line to attach them; the project team can attach too.</li>
          <li><B>Add from SEP</B>: pull in single SEP items or a whole gate. They do not come in by themselves.</li>
          <li><B>PDB topics</B> are at the bottom as one line with the number of blocking topics; <B>Show topics</B> opens the list. <B>Pin</B> the ones you want to track: you give the
            topic a name and a date, and from then on it counts like any other line. The topic itself stays in
            PDB (<B>Open in PDB</B>).</li>
        </ol>
        <Shot src={toolbarPng} width={1148} alt="The buttons above the list"
          caption="The buttons above the list. + Task, Add from SEP and the meeting buttons are for the Project Manager." />
      </Section>

      <Section title="Blocking, not blocking, placeholders">
        <ul className={bullets}>
          <li><B>Blocking</B> means the point holds the next status step of the project or a tool. Blocking lines
            come first; the counts and red numbers count only blocking points.</li>
          <li><B>LOP lines</B> start as not blocking. Open the line and press <B>Blocking: no</B> to switch it
            (Project Manager); <B>+ Task</B> has a Blocking box too. Escalation works the same for both.</li>
          <li><B>PDB topics</B> decide in PDB: a real open topic blocks; a topic Engineering committed to a date
            is <B>not blocking</B>. To change it, commit it to a date in PDB.</li>
          <li><B>Placeholders (template, not filled)</B> are template lines from PDB nobody filled in, like
            “Sampling issue 1-6”. They are folded away with their number and never count as open.</li>
        </ul>
      </Section>

      <Section title="Tool status (Werkzeugstatus)">
        <p className="mb-1.5 text-sm text-slate-300">
          <B>Werkzeugstatus</B> above the list opens one row per tool for everyone, German first (DE / EN switch,
          print button): the letters, what they mean, the blocking points, the next blocking point and the next
          sampling. Letters are written process / tool (PS / TS) as PDB holds them:
        </p>
        <ul className={bullets}>
          <li><B>C</B>: in optimization, not ready for series.</li>
          <li><B>B / C</B>: process runs, the tool is still being optimized.</li>
          <li><B>B / B</B>: the technical handover can start (tool and process run, open points left).</li>
          <li><B>B / A</B>: technical handover done, molding runs the tool on its own, process set.</li>
          <li><B>A / A</B>: guided run done, every requirement met, handover complete, engineering out.</li>
          <li><B>A / B</B> or <B>A / C</B>: process released for series, tool not accepted yet.</li>
        </ul>
      </Section>

      <Section title="Project Manager: tools without a sampling date">
        <ol className={list}>
          <li><B>PDB status</B> on top of the page: press <B>Show tools</B>. A red flag means the tool is not A/A
            and has no sampling booked. The red number counts these tools.</li>
          <li>Press <B>Flag for planning</B> on the tool, name the week and the reason, then <B>Send to PDB</B>.
            PDB Scheduling gets a request with your name and places the tool on the schedule.</li>
          <li>The tool then shows <B>requested for week of …, no slot yet</B> until a slot is booked.
            One request per tool. <B>Book in PDB</B> opens the sampling schedule.</li>
        </ol>
        <Shot src={pdbPng} width={1148} alt="PDB status box with the tool list open"
          caption="Example: two tools are not A/A and have no sampling. One is already requested, one can be flagged." />
        <Shot src={flagPng} width={448} alt="Flag for planning: week, reason and note"
          caption="Flag for planning: the week you want, why, and a note for Scheduling." />
      </Section>

      <Section title="Project Manager: every week">
        <ol className={list}>
          <li><B>Start meeting</B>. The list is recorded as it stands: what is late, what had no update.</li>
          <li>Go through <B>Meeting view</B> from the top: overdue, due this week, waiting for your check, then
            the PDB topics.</li>
          <li>For every line: change it (comment, date, responsible), or press <B>Discussed</B> if there is
            nothing to change. Press <B>Escalate</B> if it needs Cody now.</li>
          <li>Lines reported <B>Done, please check</B>: <B>Confirm</B> closes the line, <B>Reopen</B> sends it back.
            Only you close lines.</li>
          <li><B>Close meeting</B>, then <B>Send minutes</B>. The project team gets what was closed, new, moved,
            overdue and without update, by mail.</li>
        </ol>
        <Shot src={meetingPng} width={1148} alt="The list while a meeting runs"
          caption="Example of a running meeting: every line says not touched until you change it or press Discussed or Escalate." />
      </Section>

      <Section title="What escalates">
        <ul className={bullets}>
          <li>A line that is late or without update at <B>two meetings in a row</B> goes on Cody's list.</li>
          <li>A line you mark <B>Escalate</B> goes there at once.</li>
          <li>Open lines and <B>no meeting for more than 10 days</B>: the project itself is escalated, with your name.</li>
          <li>Escalations show as a <B>red number</B> on My Tasks, for the responsible and for you.</li>
        </ul>
      </Section>

      <Section title="If you are responsible for a line">
        <ul className={bullets}>
          <li>Your lines are on <B>My Tasks</B>, group LOP. Late ones first.</li>
          <li>On working days you get <B>one mail in the morning</B> when something needs you, not a mail per change.</li>
          <li>Open the line and write a short comment when something moves. No update
            for {DEFAULT_STALE_DAYS} days counts against the line.</li>
          <li>When it is finished press <B>Done, please check</B>. The Project Manager confirms.</li>
          <li>You cannot move the due date yourself. Tell the Project Manager why; a moved date stays visible.</li>
        </ul>
      </Section>

      <Section title="What the numbers measure">
        <ul className={bullets}>
          <li><B>Name and date</B>: share of open lines that have both. This is the first number on the LOP overview.</li>
          <li><B>On time</B> is measured against the <B>first</B> due date, so moving a date does not help.</li>
          <li><B>Not touched</B>: lines that were in the meeting and were neither changed nor marked.</li>
        </ul>
      </Section>
    </div>
  )
}

export default function LopHelp() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button type="button" data-testid="lop-help-button" className={`${btnBase} ${btnSizes.sm} border border-sky-500 bg-sky-900/40 text-sky-200 hover:bg-sky-800/60 hover:text-white`}
        onClick={() => setOpen(true)}>
        <CircleHelp aria-hidden="true" size={14} />How it works
      </button>
      <Dialog open={open} onClose={() => setOpen(false)} size="xl" title="Project LOP: how it works"
        description="For the Project Manager who runs the list, and for everyone who has a line on it.">
        <LopHelpContent />
      </Dialog>
    </>
  )
}
