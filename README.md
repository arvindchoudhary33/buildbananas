anyone stumbling here, 

working on a opinionated multi agent flow with claude and linear and especially keyboard driven.  ( Tested only on Linux, arch btw ) 

Eg: launch the agent for a project -> have default roles  -> discussion -> design -> builder -> verifier etc ( or change it as per your needs once every project ) 

Talk through discussion stage -> design stage designs apis, files to change, risks everything that a builder needs -> verifier writes test cases or verifies what changed 

Every stage is a new chat with no history and follows linear and every step the agent does any decisions are noted to linear at the end so you can always go
back what and why something happened. Also every chat you do with any task is always there so you always go back to that specific chat on a task you did. 

Run it, quit it or logout. everything's there.  Tasks run in background 

and every task is a worktree. And lot more.

All without lifting your finger for mouse. Every possible thing is keyboard driven. 

Click on any task to open a chat to talk or open it in linear or copy its ID or what ever you want to do with it..

Basically go bananas!!! 

Please just in case if you are interested and wants to try it, this is again a "opinionated setup" and i keep changing it for my needs 

so dont follow a branch for stable updates.

Thanks, 

PS: you can always report any crash/bugs though, contributions are welcomed. Thanks again. 


this is Bananas !!!!! 

## Running the checks

Same checks the build and verify stages run. Install the dev tools once, then:

```
uv sync                       # installs the dev group (ruff, pytest, pytest-asyncio, pytest-textual-snapshot)
uv run ruff check             # lint
uv run ruff format --check    # format check only, changes nothing
uv run pytest                 # tests
```

UI snapshot tests live in `tests/__snapshots__/test_snapshots/`. After an intended UI change, update them with `uv run pytest --snapshot-update`.
