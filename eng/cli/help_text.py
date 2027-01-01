"""AEM hands out a team's tasks and machines. Members fetch their work, nobody types it to them.

Members:
  aem next [--task N]             starts your next task, or shows the one you have again.
                                  --task: exactly this task, if you may have it now, else an error that says why not
  aem report TASK GREEN|DONE|RED|QUESTION|GO|NOGO "LINE" [--file F] [--keep] [--escalate] [--no-compact]
        GREEN: a part is good, the task goes on. DONE, RED, GO and NOGO need the file.
        RED --keep: reports RED to the lead at once, and keeps the task and its machines.
        QUESTION "WAIT HH:MM ...": AEM sets not-before itself without waking the lead.
        A look task takes GO or NOGO, not DONE. Standalone and ordinary linked NOGO reports are urgent.
        In an automatic review chain, use --escalate on the task or NOGO report to alert the lead before the round limit.
        DONE, GO, NOGO and QUESTION answer with your next task.
        --no-compact: AEM sends no /compact during this wait. For QUESTION, also with WAIT, and RED without --keep.
  aem save [--file F]             your handoff, before your context is cleared. Without the file: says how
  aem stop                        shows how to stop safely for a hold or a timed task
  aem later [TASK HH:MM|now --file F]
                                  saves your state for later. On a lead's hold, now confirms the stop and leaves TASK held.
  aem take MACHINE TASK HH:MM     a machine for your task, HH:MM is the end time
  aem until TASK --file LOG --match TEXT --by HH:MM [--fail-marker TAG] [--stall-after MINUTES] [--no-compact]
                                  wait for any repeated --match literal. Use --fail-marker for tagged failures and --stall-after for a quiet-log notice
  aem schedule add --name NAME [--in 5m] [--message TEXT]
  aem monitor add --every 30s --log FILE --match TEXT
  aem monitor add --every 30s -- COMMAND [ARG ...]
  aem job run --eta 12m [--heartbeat 2m] [--timeout 36m] [--at HH:MM | --every 1h] [--machine M] -- COMMAND [ARG ...]
                                  --eta is required per job and counts from each start. --timeout defaults to 3 x ETA or 10m, whichever is greater
                                  Jobs and command monitors require meta.shell_gate and also accept --file F or --stdin
                                  Set meta.job_hosting to true only after testing the wrapper to enable background enforcement
  aem job extend ID 10m "WHY" | cancel ID | log ID
                                  revise the ETA to 10m from now, request cancellation or read the log and acknowledge the check-in
  aem schedule|monitor|job list [--all] | show N | pause N | resume N | cancel N
  aem plugin try NAME             validate one configured machine snapshot without changing team state
  aem free MACHINE [--force]      --force: the lead, for any holder
  aem free TASK "WHY"             hands a running task back: READY again, never for you
  aem status [--json] [--last N]    aem show TASK
  aem stats [--hours N]           per member: time worked, waited and free, tasks done, notices to the lead per hour
  aem inbox [--json]              current command warning, earliest unread chat messages and pending invites
  aem chat <subcommand>           people | inbox | list | rooms | members REF | dm TARGET | send REF | read REF |
                                  ack REF --through N | group create NAME [--invite ID] | room create NAME [--topic T] |
                                  invite REF TARGET | accept|decline|join|leave|mute|unmute REF
The lead:
  aem add "TITLE" --kind K [--priority 1-3] [--before N] [--level L] [--seniority RANK] [--job F] [--done-when T] [--minutes N] [--not-before HH:MM]
          [--with-look [TEMPLATE]] [--branch NAME] [--look-rounds N] [--then TASK]
          [--quiet HH:MM-HH:MM] [--after N,N] [--look-at N,N] [--continues N] [--needs-look] [--look-by WHO,WHO]
          [--look-level L] [--machines M,M] [--only WHO,WHO] [--never WHO,WHO] [--side] [--escalate] [--hold WHY]
  aem add --batch FILE            several tasks from a JSON array, all or none. - is stdin.
                                  after, look-at, continues and then may name tasks of the file
  aem edit TASK [the same options] [--title T] [--state READY|WAITS|DROPPED]
  aem resolve TASK (--close "REASON" | --repair N)
                                  close a standalone NO GO now or when repair task N is DONE
                                  a dropped repair returns the decision to the lead
  aem answer TASK "TEXT" [--file F] [--to MEMBER]
                                  the member goes on with the task, or hand it to a free fitting member
                                  after RED --keep, the member can read the answer with aem next
  aem open TASK                   lets any eligible member have a READY task that is reserved for one member
  aem out MEMBER ["WHY"] [--keep-context]
                                  stops everything new for one member, at once. Without WHY: it is back
  aem idle-ok MEMBER --until HH:MM "WHY"
                                  marks a member idle on purpose (at most 45 min). --off ends it
  aem hold-machine MACHINE "WHY" --until HH:MM
                                  holds a machine for the lead until HH:MM. --off releases it
  aem team plan FILE              what a new team would change: names, windows, who comes and leaves, whose tasks move.
  aem team apply FILE             does it. FILE is a whole team.json, the ids stay. "hands": {"ID": "ID"} in it
                                  gives the open tasks of a member that leaves to another one
  aem team set --count N --model MODEL [--agent ASSISTANT] [--apply]
                                  a team that aem start made: N members, all on this model. Without --apply: only the plan
  aem team add MEMBER --agent ASSISTANT --model MODEL [--apply] [--lead-pane %N --from LEAD]
                                  add one assistant using a pinned lead pane. Without --apply: only the plan
  aem team recover MEMBER [--apply]  check one owned member's original empty shell. Only --apply launches the assistant
  aem team back                   the team before the last apply or set
  aem team reshuffle [--apply] [--loop-pane %N]  the team's windows first: leads, loop, members. Without --apply: only the plan
  aem team integrate [--apply] [--restore]  sets up the team's assistants, restarts idle members that need it. Without --apply: only the plan
  aem init                        makes the team's folder
  aem config [FILE]               takes the settings as JSON (- is stdin). Without FILE: prints them
  aem remote NAME SETTINGS        connect prestarted members in a private child process. See notes/remote-members.md
  aem remote-serve NAME           the central end of one connector. Used by the gateway or a fixed ssh command
  aem remote-gateway CONFIG       optional HTTPS and gRPC server for connectors. See notes/remote-gateway.md
  aem remote-register SETTINGS    enroll once over HTTPS using grpc.json and a private grpc.invite in SETTINGS
  aem remote-connect SETTINGS     connect using grpc.json or ssh.json in SETTINGS and open the adapter dashboard
                                  --headless or redirected input/output skips the dashboard
                                  q exits the adapter and leaves members running
                                  --launch first starts the members of launch.json. See notes/remote-members.md
  aem remote-dash CONNECTOR_FOLDER  optional read-only viewer of a running adapter. q closes only the viewer
  aem start                       start or restore this team in its terminal. Live if no mode was set. See notes/start-team.md
  aem run                         the supervised loop, once per team. One round every 15 seconds.
                                  In a terminal it shows the dashboard. Use aem run --stop to stop it.
                                  --stop returns at once. The next aem run waits up to 15 seconds for the old loop to end.
  aem dash                        dashboard in any window. M opens chat actions. q ends it
  aem wait [--json]               ends when the lead is needed, and says why in ten lines at most
  aem notices [--json]            prints open decisions and new notices, marks them read, and ends at once
  aem idle-confirm ID --from LEAD  confirms notice ID: no work and all members idle. Twice, then AEM asks to pause
  aem compact                     asks the loop to compact the idle session of the lead itself once. For a member: aem checkpoint
  aem clear --file FILE | --cancel  queues a manual clear after saving a lead handoff, or cancels it before delivery
  aem lead-guard start|end        pauses or resumes automatic clearing for this lead
  aem lead-save [--file FILE]     writes instructions or registers the requested lead handoff
  aem lead-restore                names the handoff for a cleared lead session
  aem checkpoint MEMBER           asks a warm, idle member once to save. After a valid handoff, AEM clears it. Says why if it can't
  aem mode live|dry|off           switches the loop, at once. live: it types into the members' windows.
                                  dry: it only says what it would type

WHO is a member or a group. --after waits for the second look too. --look-at waits for the work.
On add, --with-look queues an independent review after DONE. Use {task}, {job}, {report}, {line} and {branch} in TEMPLATE.
--then N implies --with-look and makes existing task N wait for GO. After --look-rounds rejections (default 3), the lead decides.
--before N: goes ahead of READY task N of the same priority, whatever the usual order says. N never waits for it.
--continues N: this task goes on from task N; AEM does not clear the context if this member did N last.
--side: one watch beside a main task. While waiting it allows other work. Otherwise only higher priority work goes first.
--hold: stops the task or keeps it back, until --state READY. Its member gets it back first.
--seniority sets a minimum of junior, senior, staff, srstaff or principal. Edit with "" to clear it.
--only can leave a task waiting for a particular member.

--from NAME says who you are when your pane in the team's terminal (meta.terminal) doesn't. One folder holds all of a team: --dir, else $ENG_DIR, else
.temp/eng-mgr in the main checkout of the git repo you are in. Guide to its team.json: notes/team-json.md."""
