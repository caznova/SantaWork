import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from './configBootstrap';
import { worktreeGit } from './worktreeMetadata';

const inside = (dir: string, root: string) => dir === root || dir.startsWith(root + path.sep);
const refuse = (dir: string, reason: string): never => { throw new Error(`Unsafe scratch path ${dir}: ${reason}`); };

/** Only three bounded metadata levels; never walk recursively or follow a scratch-level symlink. */
export class ScratchDirectory {
  private identities: fs.Stats[] = [];
  private constructor(private levels: string[], private repoRoot: string) {}

  private directory(dir: string): fs.Stats {
    const stat = fs.lstatSync(dir);
    if (stat.isSymbolicLink() || !stat.isDirectory()) refuse(dir, 'must be a real directory, not a symlink');
    if (!process.getuid || stat.uid !== process.getuid()) refuse(dir, 'not owned by the current uid');
    return stat;
  }

  private async checkoutRoots(): Promise<string[]> {
    let listing: string;
    try { listing = await worktreeGit(this.repoRoot, ['worktree', 'list', '--porcelain', '-z']); }
    catch (err: any) {
      if (!/not a git repository/.test(String(err.stderr))) refuse(this.repoRoot, `cannot verify worktrees: ${err.message}`);
      listing = ''; // preserve scratch support for a non-git launch directory
    }
    const roots = [fs.realpathSync(this.repoRoot)];
    for (const field of listing.split('\0')) {
      if (!field.startsWith('worktree ')) continue;
      const dir = field.slice('worktree '.length);
      try { roots.push(fs.realpathSync(dir)); }
      catch (err: any) {
        if (err.code !== 'ENOENT') refuse(dir, `cannot verify worktree: ${err.message}`);
        // A prunable, absent checkout cannot contain an existing scratch directory.
      }
    }
    return roots;
  }

  private outsideCheckouts(dir: string, roots: string[]): void {
    const checkout = roots.find(root => inside(dir, root));
    if (checkout) refuse(dir, `is inside repository/worktree ${checkout}`);
  }

  static async create(home: string, pipelineId: string, taskId: string, repoRoot: string): Promise<ScratchDirectory> {
    for (const id of [pipelineId, taskId]) {
      if (!/^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$/.test(id)) refuse(id, 'invalid scratch path segment');
    }
    // The state home may use OS symlinks; only the scratch levels must not.
    const state = path.resolve(santaworkHome(process.env, home));
    let parent = state;
    while (!fs.existsSync(parent)) parent = path.dirname(parent);
    const root = path.join(fs.realpathSync(parent), path.relative(parent, state), 'scratch');
    const scratch = new ScratchDirectory([root, path.join(root, pipelineId), path.join(root, pipelineId, taskId)], repoRoot);
    const roots = await scratch.checkoutRoots();
    scratch.outsideCheckouts(root, roots); // do not even create storage in a checkout
    fs.mkdirSync(path.dirname(root), { recursive: true, mode: 0o700 });
    if (fs.realpathSync(state) !== path.dirname(root)) refuse(state, 'state path changed during scratch creation');
    for (const [i, dir] of scratch.levels.entries()) {
      let existed = false;
      try { fs.mkdirSync(dir, { mode: 0o700 }); }
      catch (err: any) { if (err.code !== 'EEXIST') throw err; existed = true; }
      const stat = scratch.directory(dir); // verify after create, including concurrent root/parent creation
      if (i === 2 && existed) refuse(dir, 'already exists; task scratch must be fresh');
      scratch.identities.push(stat);
    }
    scratch.outsideCheckouts(scratch.verifyDirectories(), roots);
    return scratch;
  }

  /** No await between the final lstat/realpath checks and the caller's spawn/rmdir. */
  verifyDirectories(): string {
    for (const [i, dir] of this.levels.entries()) {
      const stat = this.directory(dir), original = this.identities[i];
      if (stat.dev !== original.dev || stat.ino !== original.ino) refuse(dir, 'directory changed after preparation');
    }
    const root = fs.realpathSync(this.levels[0]);
    const dir = fs.realpathSync(this.levels[2]);
    if (root !== this.levels[0] || dir !== path.join(root, path.basename(this.levels[1]), path.basename(this.levels[2]))) {
      refuse(this.levels[2], 'realpath escaped the prepared scratch tree');
    }
    return dir;
  }

  async verify(): Promise<string> {
    const roots = await this.checkoutRoots(); // async git first; recheck paths after all I/O waits
    const dir = this.verifyDirectories();
    this.outsideCheckouts(dir, roots);
    return dir;
  }
}
