"""Read declared waits from task and report history."""

from .loop_tasks import WAITING


def declared(db, who, now):
    return db.execute(f"""SELECT task.id AS task, report.id, report.at, report.state, task.not_before
                       FROM task JOIN report ON report.id = (SELECT r.id FROM report r WHERE r.task = task.id
                           AND state <> 'GREEN' ORDER BY id DESC LIMIT 1)
                       WHERE task.member = ? AND task.hold = '' AND report.member = task.member AND
                           ((task.id IN (SELECT id FROM task WHERE {WAITING}) AND report.state IN ('QUESTION', 'RED'))
                           OR (task.state = 'READY' AND task.not_before > ? AND report.state = 'WAIT'))
                       ORDER BY report.id DESC LIMIT 1""", (who, now)).fetchone()


def marked(db, who):
    """Find a lead's explicit WAITS edit without using unrelated task edits as a wait clock."""
    return db.execute("""SELECT task.id AS task, log.id, log.at FROM task JOIN log ON log.task = task.id
                      WHERE task.state = 'WAITS' AND task.hold = '' AND task.member = ?
                        AND log.act LIKE 'edited: %'
                        AND ', ' || substr(log.act, 9) || ', ' LIKE '%, state, %'
                      ORDER BY log.id DESC LIMIT 1""", (who,)).fetchone()
