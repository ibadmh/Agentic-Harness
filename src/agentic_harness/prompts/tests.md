Write the acceptance tests for the task below, before the code exists. Create only these files: {acceptance}

- Turn every entry in `criteria` into at least one test, through the public interface named in `interface`.
- Test behaviour with concrete values. Do not test private details, exact wording of messages, or anything the task does not state; a correct solution you did not imagine must pass.
{cases}- Put the id of each entry in `cases` in the name of its test.
- The tests must be able to pass with no network, no GPU and no real devices. Use small data written in the test.
{scout}- Read neighbouring tests first and follow their framework and style.
- Do not write the feature itself, and do not skip tests.

A failing run is expected now. Check only that the failure comes from the missing feature rather than from a mistake in the test.
