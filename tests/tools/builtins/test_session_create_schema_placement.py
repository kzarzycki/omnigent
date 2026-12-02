"""The sys_session_create schema must say a named environment is top-level."""

from omnigent.tools.builtins.spawn import SysSessionCreateTool

ENVIRONMENT_SENTENCE = (
    "With placement='same_host', an environment_id starts the session on the host "
    "and workspace its project pins, top-level in that project, outside this "
    "session's family."
)


def test_description_states_named_environment_is_top_level() -> None:
    assert ENVIRONMENT_SENTENCE in SysSessionCreateTool.description()


def test_environment_and_placement_properties_state_top_level() -> None:
    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]
    assert "top-level session" in properties["environment_id"]["description"]
    assert "top-level" in properties["placement"]["description"]


def test_cloud_environment_id_is_an_advertised_argument() -> None:
    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]
    assert properties["cloud_environment_id"]["type"] == "string"
    assert properties["remote_url"]["type"] == "string"
    assert properties["cloud_ref"]["type"] == "string"


def test_mcp_registry_services_is_an_advertised_argument() -> None:
    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]
    assert properties["mcp_registry_services"]["type"] == "array"
    assert properties["mcp_registry_services"]["items"] == {"type": "string"}


def test_labels_is_an_advertised_argument() -> None:
    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]
    assert properties["labels"]["type"] == "object"
    assert properties["labels"]["additionalProperties"] == {"type": "string"}
