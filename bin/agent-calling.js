#!/usr/bin/env node
import { spawn } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const packageRoot = dirname(__dirname);
const args = process.argv.slice(2);

if (args.length === 0 || args[0] === 'mcp') {
  const pythonArgs = [join(packageRoot, 'python', 'start_worker.py'), '--mcp', ...args.slice(args[0] === 'mcp' ? 1 : 0)];
  const child = spawn('python', pythonArgs, {
    stdio: 'inherit',
    env: {
      ...process.env,
      PYTHONDONTWRITEBYTECODE: process.env.PYTHONDONTWRITEBYTECODE || '1',
    },
  });

  child.on('exit', (code, signal) => {
    if (signal) {
      process.kill(process.pid, signal);
      return;
    }
    process.exit(code ?? 0);
  });
} else {
  console.error('Usage: agent-calling mcp');
  process.exit(2);
}