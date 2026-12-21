"""Pluggable TopologyExtractor package exports (ADR-013, ADR-019)."""

from control_plane.memory.extractors.base import (
    ExtractedTopology,
    TopologyExtractor,
    TopologyExtractorRegistry,
)
from control_plane.memory.extractors.python_extractor import PythonTopologyExtractor
from control_plane.memory.extractors.scip_extractor import (
    ScipExtractionDiagnostics,
    ScipIndexData,
    ScipTopologyExtractor,
    load_scip_index,
)
from control_plane.memory.extractors.treesitter_extractor import TreeSitterTopologyExtractor
from control_plane.memory.extractors.typescript_extractor import TypeScriptTopologyExtractor


def build_default_extractor_registry() -> TopologyExtractorRegistry:
    return TopologyExtractorRegistry(
        [
            PythonTopologyExtractor(),
            TypeScriptTopologyExtractor(),
            TreeSitterTopologyExtractor(),
        ]
    )


__all__ = [
    "ExtractedTopology",
    "PythonTopologyExtractor",
    "ScipExtractionDiagnostics",
    "ScipIndexData",
    "ScipTopologyExtractor",
    "TopologyExtractor",
    "TopologyExtractorRegistry",
    "TreeSitterTopologyExtractor",
    "TypeScriptTopologyExtractor",
    "build_default_extractor_registry",
    "load_scip_index",
]
