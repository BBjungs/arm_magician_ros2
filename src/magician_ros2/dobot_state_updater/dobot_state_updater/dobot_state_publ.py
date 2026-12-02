import rclpy
from rclpy.node import Node
from sensor_msgs.msg import JointState
from geometry_msgs.msg import PoseStamped
from geometry_msgs.msg import TransformStamped
from tf2_ros import TransformBroadcaster
import math
import json
import struct
from contextlib import suppress
from dobot_msgs.msg import GripperStatus, DobotAlarmCodes
import os
from std_msgs.msg import Float64, Float64MultiArray, String

from dobot_driver.dobot_handle import bot


def quaternion_from_yaw_degrees(yaw_degrees):
    half_yaw = math.radians(yaw_degrees) / 2.0
    return (0.0, 0.0, math.sin(half_yaw), math.cos(half_yaw))


class DobotPublisher(Node):

    def __init__(self):
        super().__init__('dobot_state_publisher')
        self.publisher_joints = self.create_publisher(JointState, 'dobot_joint_states', 10)
        self.publisher_joints_rviz = self.create_publisher(JointState, 'joint_states', 10)
        self.publisher_TCP = self.create_publisher(PoseStamped, 'dobot_TCP', 10)
        self.publisher_pose_raw = self.create_publisher(Float64MultiArray, 'dobot_pose_raw', 10)
        self.publisher_alarms = self.create_publisher(DobotAlarmCodes, 'dobot_alarms', 10)
        self.publisher_identity = self.create_publisher(String, 'dobot_hardware_identity', 1)
        self.identity_timer = self.create_timer(2., self.publish_identity)
        self.identity = None
        self.device_ms = None
        self.subscription = self.create_subscription(GripperStatus, 'gripper_status_rviz', self.listener_callback, 10)
        timer_period = 0.05  # 50ms = 20Hz
        self.timer = self.create_timer(timer_period, self.timer_callback)
        timer_period_alarms = 0.1 # 100ms = 10 Hz
        self.timer_alarms = self.create_timer(timer_period_alarms, self.timer_callback_alarms)
        self.br = TransformBroadcaster(self)
        self.gripper_width = 0.0
        self.RAIL_IN_USE = False

        if os.environ.get('MAGICIAN_RAIL_IN_USE') == "true":
            self.RAIL_IN_USE = True
            self.publisher_rail = self.create_publisher(Float64, 'dobot_rail_pose', 10)

    def listener_callback(self, msg):
        if msg.status == "opened":
            self.gripper_width = 0.0135
        elif msg.status == "closed":
            self.gripper_width = 0.0

    def ignore_msg(self):
        bot.reset_input_buffer()

    def publish_identity(self):
        try:
            uptime = bot.get_device_time()
            if type(uptime) is not int:
                raise ValueError('Dobot device clock unavailable')
            if self.identity is None or (self.device_ms is not None and uptime < self.device_ms):
                serial = (bot.get_device_serial_number() or '').strip('\x00 ')
                version = bot.get_device_version()
                if not serial or not version or len(version) != 3:
                    raise ValueError('Dobot serial or firmware unavailable')
                self.identity = {'serial': serial, 'firmware': '.'.join(map(str, version))}
            self.device_ms = uptime
            payload = dict(self.identity, uptime_ms=uptime)
        except (OSError, ValueError, TypeError, struct.error):
            self.identity = None
            payload = {'error': 'Dobot identity or device clock could not be read'}
        self.publisher_identity.publish(String(data=json.dumps(payload)))

    @staticmethod
    def check_received_msg_type(msg):
        for digit in msg:
            if isinstance(digit, float):
                return False
        return True

    def timer_callback_alarms(self):
        with suppress(ValueError, TypeError, struct.error):
            alarms_array = bot.get_alarms_state()
            # self.get_logger().info("Raw alarms:  {0}".format(alarms_array))
            if (self.RAIL_IN_USE == True) and (isinstance(alarms_array, float)):
                self.timer_alarms.reset()
            if alarms_array == None:
                self.ignore_msg()
            if alarms_array != None:
                if DobotPublisher.check_received_msg_type(alarms_array):
                    alarms_msg = DobotAlarmCodes()
                    alarms_msg.header.stamp = self.get_clock().now().to_msg()
                    for i, x in enumerate(alarms_array):
                        for j in range(8):
                            if x & (1<<j) > 0:
                                alarm_value = 8*i + j
                                alarms_msg.alarms_list.append(int(f'{alarm_value:x}'))
                    self.publisher_alarms.publish(alarms_msg)
                else:
                    self.ignore_msg()


    def timer_callback(self):

        with suppress(ValueError, TypeError, struct.error):
            [x, y, z, r, theta1, theta2, theta3, theta4] = bot.get_pose()

            msg = Float64MultiArray()
            msg.data = [x/1000, y/1000, z/1000, r]
            self.publisher_pose_raw.publish(msg)

            joint_state = JointState()
            now = self.get_clock().now()
            joint_state.header.stamp = now.to_msg()
            joint_state.name = ['magician_joint_1', 'magician_joint_2', 'magician_joint_3', 'magician_joint_4', 'magician_joint_prismatic_l']
            joint_state.position = [math.radians(theta1), math.radians(theta2), math.radians(theta3 - theta2), math.radians(theta4), self.gripper_width]
            # self.get_logger().info("JT1:{0} JT2:{1} JT3:{2} JT4:{3}".format(theta1, theta2, theta3, theta4))
            self.publisher_joints_rviz.publish(joint_state)
            joint_state.position = [math.radians(theta1), math.radians(theta2), math.radians(theta3), math.radians(theta4), self.gripper_width]
            self.publisher_joints.publish(joint_state)

            ####################################################
            dobot_TCP = PoseStamped()
            dobot_TCP.header.frame_id = 'magician_base_link'
            dobot_TCP.header.stamp = now.to_msg()
            dobot_TCP.pose.position.x = x/1000
            dobot_TCP.pose.position.y = y/1000
            dobot_TCP.pose.position.z = z/1000

            q = quaternion_from_yaw_degrees(r)
            dobot_TCP.pose.orientation.x = q[0]
            dobot_TCP.pose.orientation.y = q[1]
            dobot_TCP.pose.orientation.z = q[2]
            dobot_TCP.pose.orientation.w = q[3]
            self.publisher_TCP.publish(dobot_TCP)
            ####################################################

            t = TransformStamped()
            t.header.stamp = now.to_msg()
            t.header.frame_id = 'magician_base_link'
            t.child_frame_id = 'TCP'
            t.transform.translation.x = x/1000
            t.transform.translation.y = y/1000
            t.transform.translation.z = z/1000

            # self.get_logger().info("x:{0} y:{1} z:{2} r:{3}".format(x/1000, y/1000, z/1000, r))

            q = quaternion_from_yaw_degrees(r)
            t.transform.rotation.x = q[0]
            t.transform.rotation.y = q[1]
            t.transform.rotation.z = q[2]
            t.transform.rotation.w = q[3]

            self.br.sendTransform(t)

            if self.RAIL_IN_USE == True:
                dobot_rail_pose = Float64()
                dobot_rail_pose.data = float(bot.get_sliding_rail_pose())
                self.publisher_rail.publish(dobot_rail_pose)

def main(args=None):
    rclpy.init(args=args)

    minimal_publisher = DobotPublisher()

    rclpy.spin(minimal_publisher)
    minimal_publisher.destroy_node()
    rclpy.shutdown()


if __name__ == '__main__':
    main()
