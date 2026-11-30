from unfurl.configurator import Configurator


class ManualStep(Configurator):
    def run(self, task):
        instructions = task.inputs["instructions"]
        schema = {
            "type": "object",
            "properties": {"ticket": {"type": "string"}},
            "required": ["ticket"],
        }
        result = task.step_result(instructions, schema)
        if result is None:
            yield task.awaiting(instructions, schema)
        elif "error" in result:
            yield task.done(
                False, modified=result.get("modified"), result=result["error"]
            )
        else:
            task.target.attributes["ticket"] = result["outputs"]["ticket"]
            yield task.done(True, modified=True)
