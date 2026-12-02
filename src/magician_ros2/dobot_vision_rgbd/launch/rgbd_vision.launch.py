from pathlib import Path
from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    config = str(Path(get_package_share_directory('dobot_vision_rgbd')) / 'config' / 'rgbd_vision.yaml')
    def camera_topic(*parts):
        return PathJoinSubstitution(['/', LaunchConfiguration('camera_namespace'), *parts])

    return LaunchDescription([
        DeclareLaunchArgument('camera_namespace', default_value='camera'),
        DeclareLaunchArgument('camera_expected_fps', default_value='30.0'),
        DeclareLaunchArgument('camera_minimum_fps', default_value='20.0'),
        DeclareLaunchArgument('camera_freshness_timeout_s', default_value='1.5'),
        DeclareLaunchArgument('enable_cloud_health_validation', default_value='false',
                              choices=['true', 'false']),
        Node(
            package='dobot_vision_rgbd', executable='camera_health_node',
            name='camera_health', output='screen', respawn=True,
            respawn_delay=2.0,
            parameters=[{
                'rgb_topic': camera_topic('color', 'camera_info'),
                'depth_topic': camera_topic('depth', 'camera_info'),
                'cloud_topic': camera_topic('depth', 'points'),
                'protection_service': camera_topic('get_ldp_protection_status'),
                'expected_fps': ParameterValue(
                    LaunchConfiguration('camera_expected_fps'), value_type=float,
                ),
                'minimum_fps': ParameterValue(
                    LaunchConfiguration('camera_minimum_fps'), value_type=float,
                ),
                'freshness_timeout_s': ParameterValue(
                    LaunchConfiguration('camera_freshness_timeout_s'), value_type=float,
                ),
                'enable_cloud_health_validation': ParameterValue(
                    LaunchConfiguration('enable_cloud_health_validation'), value_type=bool,
                ),
            }],
        ),
        DeclareLaunchArgument('debug_enabled', default_value='false'),
        DeclareLaunchArgument('start_object_fusion', default_value='false',
                              choices=['true', 'false']),
        Node(
            package='dobot_vision_rgbd', executable='object_fusion_node',
            name='object_fusion_node', output='screen', parameters=[config, {
                'color_topic': camera_topic('color', 'image_raw'),
                'depth_topic': camera_topic('depth', 'image_raw'),
                'camera_info_topic': camera_topic('color', 'camera_info'),
                'debug_enabled': ParameterValue(LaunchConfiguration('debug_enabled'), value_type=bool),
                'dry_run': True, 'allow_real_motion': False,
            }], condition=IfCondition(LaunchConfiguration('start_object_fusion')),
        ),
    ])
