import os
from typing import Any, Dict, Iterator, List, Literal, Optional, Union, cast

from ...logs import is_sensitive, getLogger

from ...localenv import LocalEnv, Project
from ...util import API_VERSION
from flask import abort, make_response
from ruamel.yaml.comments import CommentedMap

from . import EnvVar

logger = getLogger("unfurl.gui")


def _setdefault_map(config: Dict[str, Any], key: str) -> CommentedMap:
    """dict.setdefault() only substitutes when the key is absent, but a key
    present with a null value is common in generated config -- `unfurl init`
    writes an `environments:` key followed only by comments, which parses as
    None."""
    value = config.get(key)
    if value is None:
        value = config[key] = CommentedMap()
    return value


def _get_env_vars(envs: Dict[str, dict], env_name: str) -> Dict[str, Any]:
    env = envs.get(env_name)
    if env:
        return env.get("variables", {})
    return {}


def _set_env_var(
    environments: Dict[str, dict], env_name: str, key: str, val: Any
) -> Dict[str, Any]:
    env = environments.setdefault(env_name, CommentedMap())
    variables = env.setdefault("variables", CommentedMap())
    variables[key] = val
    return variables


def _is_secret(envvar: EnvVar) -> bool:
    return envvar.get("sensitive", envvar["masked"])


def _create_secret_include(project: Project) -> None:
    """Create the file in "local" that the project's config includes, or refuse the request."""
    config = project.localConfig.config
    local = os.path.join(config.get_base_dir(), "local", "")
    for path in config.get_files():
        if path.startswith(local) and not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                f.write(f"apiVersion: {API_VERSION}\nkind: Project\n")
            logger.info('created "%s" to save secrets in', path)
            project.reload()
            return
    message = (
        "Can't save a secret: this project has no private file for it. "
        'Add "+?include-local: local/unfurl.yaml" to its unfurl.yaml'
        ' and make sure git ignores the "local" folder.'
    )
    abort(make_response({"code": "BAD_REQUEST", "message": message}, 400))


def set_variables(localenv: LocalEnv, env_vars: List[EnvVar]) -> None:
    # reload immediately in case of user edits
    project = localenv.project or localenv.homeProject
    assert project
    project.reload()
    if project.localConfig.find_secret_include()[1] is None and any(
        _is_secret(envvar) and not envvar.get("_destroy") for envvar in env_vars
    ):
        _create_secret_include(project)

    config = cast(Dict[str, Dict], project.localConfig.config.config)
    assert config
    envs = _setdefault_map(config, "environments")

    secret_config_key, secret_config = project.localConfig.find_secret_include()
    if secret_config is not None:
        secret_environments = cast(
            Optional[Dict[str, Dict]],
            _setdefault_map(secret_config, "environments"),
        )
    else:
        secret_environments = None

    modified_secrets = False
    modified_config = False
    for envvar in env_vars:
        environment_scope = envvar["environment_scope"]
        env_name = "defaults" if environment_scope == "*" else environment_scope
        config_env_vars = _get_env_vars(envs, env_name)
        if secret_environments is not None:
            secret_env_vars = _get_env_vars(secret_environments, env_name)
        else:
            secret_env_vars = {}
        key = envvar["key"]
        value = envvar.get("secret_value", envvar.get("value"))
        if envvar["variable_type"] == "file":
            value = {"eval": dict(tempfile=value)}
        if envvar.get("_destroy"):
            if key in config_env_vars:
                modified_config = True
                del config_env_vars[key]
            if key in secret_env_vars:
                modified_secrets = True
                del secret_env_vars[key]
        else:
            if _is_secret(envvar):
                assert secret_environments is not None
                secret_val = {"eval": dict(sensitive=value)}  # mark sensitive
                _set_env_var(secret_environments, env_name, key, secret_val)
                modified_secrets = True
                if key in config_env_vars:
                    modified_config = True
                    del config_env_vars[key]
            else:
                if key in secret_env_vars:  # in case masked flag changed
                    modified_secrets = True
                    del secret_env_vars[key]
                _set_env_var(envs, env_name, key, value)
                modified_config = True
    if modified_secrets and secret_config_key:
        project.localConfig.config.save_include(secret_config_key)
    if modified_config:
        project.localConfig.config.save()
    if modified_secrets or modified_config:
        project.reload()


def yield_variables(localenv) -> Iterator[EnvVar]:
    project = localenv.project or localenv.homeProject
    assert project
    for env_name, context in project.contexts.items():
        env_vars = context and context.get("variables")
        if not env_vars:
            continue
        if env_name == "defaults":
            scope = "*"
        else:
            scope = env_name
        for name, value in env_vars.items():
            masked = is_sensitive(value)
            variable_type: Union[Literal["env_var"], Literal["file"]] = "env_var"
            if isinstance(value, dict) and "eval" in value:
                eval_ref = value["eval"]
                if "sensitive" in eval_ref:
                    masked = True
                    value = eval_ref["sensitive"]
            if isinstance(value, dict) and "eval" in value:
                eval_ref = value["eval"]
                if "tempfile" in eval_ref:
                    variable_type = "file"
                    value = eval_ref["tempfile"]
            yield EnvVar(
                id=scope + ":" + name,
                key=name,
                masked=masked,
                variable_type=variable_type,
                value=value,
                environment_scope=scope,
                protected=False,
                raw=False,
            )
