"""The loop and other callers can still use the original eng entry points."""
from test_eng import Case, eng


class CoreStore(Case):
    def test_assignment_and_messages_share_the_callers_transaction(self):
        main = self.add(machines=["bench"])
        side = self.add(side=True)
        self.gets("ada", main)
        eng.next_task("ada", side)
        with eng.data() as db:
            self.assertEqual(eng.running(db, "ada")["id"], main)
            self.assertEqual(eng.side_running(db, "ada")["id"], side)
            self.assertEqual(eng.last_task(db, "ada"), main)
            self.assertEqual(eng.held(db, main), ["bench"])
            eng.message(db, "ada", "first")
            eng.message(db, "ada", "second")
            self.assertEqual(eng.messages(db, "ada"), ["first", "second"])
            self.assertEqual(eng.messages(db, "ada"), [])

    def test_failed_link_edit_rolls_back_names_and_dependencies(self):
        main = self.add(only=["ada"])
        look = self.add(look_at=[main])
        with self.assertRaisesRegex(eng.No, "wait for itself"):
            with eng.data() as db:
                eng.set_lists(db, main, {"after": [look]}, {"only": ["ben"]})
        with eng.data() as db:
            self.assertEqual(eng.names(db, main, "only"), ["ada"])
            self.assertEqual(eng.col(db, f"SELECT id FROM task WHERE {eng.OPEN} AND {eng.LOOK}"), [look])
        self.gets("ada", main)
