-- MySQL 容器首次启动时执行（仅当 mysql_data 卷为空）。
-- 主库 ecommerce 由 MYSQL_DATABASE 环境变量创建，这里只补测试库。
--
-- ⚠️ MySQL 初始化脚本不支持环境变量插值，所以应用用户名在此硬编码。
--    若在 .env 里改了 MYSQL_USER，必须同步修改下面两处 'ecommerce'。

CREATE DATABASE IF NOT EXISTS `ecommerce_test`
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_0900_ai_ci;

GRANT ALL PRIVILEGES ON `ecommerce_test`.* TO 'ecommerce'@'%';
FLUSH PRIVILEGES;
