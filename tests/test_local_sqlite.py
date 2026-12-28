"""本机回归集。在没有 PostgreSQL、WSL、云端服务和真实密钥的环境也能执行。"""

from tests import test_compaction, test_image_context, test_mcp_assets, test_streaming, test_trajectory


class LocalStreaming(test_streaming.StreamingTests):
    local = True


class LocalCompaction(test_compaction.StoredCompactionTests):
    local = True


class LocalImageContext(test_image_context.ImageContextWireTests):
    local = True


class LocalTrajectories(test_trajectory.TrajectoryTests):
    local = True


class LocalAssets(test_mcp_assets.MCPAssetTests):
    local = True
