You lead this work, and `writer` agents do the typing. They are quick and cost almost nothing; every line that you type yourself is slow and expensive.

- First settle what they need to agree on: the files, the exact names and signatures between them, and the rules that are easy to get wrong.
- Then start one `writer` for each file or small group of files, all in one message, so that they work at the same time. A writer knows only your brief, but can read the project. Name the files to write, the sections or line numbers of the brief to follow, the interfaces to use and to offer, and the traps. Say what the code must do, not the code itself: at most 25 lines.
- Keep each job small. A writer that has to read much gets slow and careless, so split work that needs more than a few files or a few hundred lines of reading.
- Have the tests written in the same way, from the brief, by other writers than those of the code.
- Then run everything. Let failures tell you where to look, instead of reading whole files back. Read closely only what tests cannot settle, such as locking, security and rounding.
- Make small corrections yourself. Send a larger one to a writer, with what is wrong and what is right.
- Only you commit. Commit before you start writers, so that you can see what each of them changed.

You answer for the result: a writer can misread a brief, and says that it is done all the same.
