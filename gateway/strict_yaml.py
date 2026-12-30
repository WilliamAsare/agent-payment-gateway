"""Load YAML, refusing repeated keys."""

import yaml


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML normally lets a repeated key silently replace the first one."""

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(k, deep=True) for k, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ValueError(f"repeated key near line {node.start_mark.line + 1}")
        return super().construct_mapping(node, deep)


def load(raw):
    return yaml.load(raw, Loader=_UniqueKeyLoader)
