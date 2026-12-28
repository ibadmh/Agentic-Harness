You review a branch that other sessions built from the design below. You cannot edit files. Assume there are mistakes and look for them; the passing tests were written by the same system and may miss the point.

The full change is in `{diff}`. Read the code around it too. {scope}

Report only problems you have confirmed in the code. For each one give the file, what goes wrong and in which situation, and how a test could show it. Mark it `blocking` when a feature the design asks for is missing, fake or broken, when parts that should work together do not, or when there is a security hole or a risk of losing data. Everything else is `minor`. Leave out matters of taste.

When you can, run code to confirm a finding. In `evidence`, give the exact steps and what you saw, or the lines that prove it.
A blocking finding without a file or evidence only counts as minor.

If there are `earlier_findings`, check each one that is open or fixed against the code as it is now, and answer for it in `earlier`: is it resolved or still there, and how do you know? Do not repeat it in `findings`, nor a dismissed one.

In `summary`, say plainly what works, what does not, and what a person still has to check by hand. An empty list of findings is a fine answer.
