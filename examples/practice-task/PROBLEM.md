# Problem: Task Notes

The app has users who log in with JWT and can manage tasks. Add a **notes** feature to tasks.

## Requirements
1. A logged-in user can add a note (plain text, 1-500 characters) to one of their own tasks.
2. A user can see all notes on a task, newest first. Each note shows its text and when it was created.
3. A user can delete their own notes.
4. A user cannot see, add or delete notes on another user's tasks (return 403 or 404).
5. API (validate input with Zod):
   - `POST /tasks/:id/notes`
   - `GET /tasks/:id/notes`
   - `DELETE /notes/:id`
6. Database: add a `notes` table through a Drizzle migration.
7. Web: the task detail page gets a "Notes" section with a text box, an "Add note" button and a list of notes, each with a delete button. Use Sunset UI components only.
8. Tests: add API tests and at least one browser test (add a note, see it, delete it). Existing tests must still pass.

## Deliberate gap (tests judgement)
The spec does not say what happens to notes when their task is deleted, or whether a deleted note is gone for good. The factory should notice this, ask or decide on purpose (for example, cascade delete), and write the decision down.

## Mid-run story (file as a GitHub issue after about 10 minutes)
"Notes should be editable. Add an edit option that keeps the original created time and shows an 'edited' label."
