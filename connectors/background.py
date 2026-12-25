"""Long work that Mia does while the conversation goes on. `core/jobs.py` does it."""
from core.tools import Connector, Context, tool


class Background(Connector):
    name = "background"

    async def prompt(self, ctx: Context) -> str:
        jobs = ctx.jobs.in_chat(ctx.chat.id) if ctx.jobs else []
        if not jobs:
            return ""
        lines = "\n".join(f"- ID '{j['_id']}': {j['title']}" for j in jobs)
        return ("--- WHAT YOU ARE DOING IN THE BACKGROUND FOR THIS CHAT ---\n"
                f"{lines}\nThe results will come as separate messages. Do not start the same thing again. "
                "If you are asked how it is going, say honestly that you are still working on it.")

    @tool(in_voice=True)
    async def start_background_job(self, ctx: Context, title: str, request: str) -> dict:
        """Do something long in the background while you go on talking: deep research, comparing many sources, a long report, several slow steps in a row.
        Use it whenever the work will clearly take more than a minute. You get the result later and send it as a separate message by yourself.
        Quick questions, a single search or one picture do not belong here: answer those at once.
        After calling this tool, tell the person in one short sentence what you have started. Do not give the result now and do not name a time.
        Args:
            title: A few words on what you are doing, in the language of the conversation.
            request: Everything needed to do it without asking again: the question, the details and wishes of the person, the expected form of the result.
        """
        if not ctx.jobs:
            return {"error": "Not possible here, do it now."}
        job_id = await ctx.jobs.start(ctx, title, request)
        if not job_id:
            return {"error": "You are doing too many things in this chat already. Finish one of them first."}
        return {"result": "Started. The result will come later as a separate message.", "job_id": job_id}

    @tool
    async def cancel_background_job(self, ctx: Context, job_id: str) -> dict:
        """Stop something that you are doing in the background, because the person does not need it any more.
        Args:
            job_id: The ID from the list of what you are doing in the background.
        """
        if ctx.jobs and await ctx.jobs.cancel(ctx.chat.id, job_id):
            return {"result": "Stopped."}
        return {"error": "There is no such job in this chat."}
