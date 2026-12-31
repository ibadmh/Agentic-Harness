The commands that decide were run on a fresh copy of your files, and not all of them pass. The full output is in `/checks`.

{report}

Find the cause and repair it. Never skip or weaken a test to get a pass. If something passes here and fails there, look for a file that git ignores, a package that no manifest names, or a need for the network. Then run the failing commands again, and answer as before: the summary is about the whole work, not only this repair.
