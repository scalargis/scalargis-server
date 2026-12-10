import os
import re
import uuid
from flask import url_for


def natural_key(name):
    """Compare names without case and compare digit groups by value."""
    return [int(part) if index % 2 else part
            for index, part in enumerate(re.split(r'(\d+)', name.casefold()))]


def path_hierarchy(dir_endpoint, file_endpoint, root, folder, base_path, path, files_filter, files_exclude, dirs_exclude, recursive):

    name = os.path.basename(path)

    hierarchy = {
        'name': name,
        'type': ''
    }

    if os.path.isdir(path):
        try:
            hierarchy['type'] = 'folder'
            hierarchy['folder_id'] = str(uuid.uuid4().hex)
            hierarchy['resource_url'] = url_for(dir_endpoint, folder=folder, path=base_path).replace(r'//', r'/')
            entries = sorted(os.listdir(path), key=lambda entry: (
                not os.path.isdir(os.path.join(path, entry)), natural_key(entry), entry
            ))
            hierarchy['children'] = [
                path_hierarchy(dir_endpoint, file_endpoint, root, folder, ''.join([base_path, r'/',  contents]).replace(r'//',r'/'), os.path.join(path, contents), files_filter, files_exclude, dirs_exclude, recursive)
                for contents in entries
                if (os.path.isdir(os.path.join(path, contents)) and not contents.lower() in tuple(dirs_exclude) and recursive) or
                (not os.path.isdir(os.path.join(path, contents)) and
                 (len(files_filter) == 0 or contents.lower().endswith(tuple(files_filter))) and
                 (len(files_exclude) == 0 or not contents.lower().endswith(tuple(files_exclude)))
                 )
            ]
        except:
            pass
    else:
        try:
            hierarchy['type'] = 'file'
            hierarchy['resource_url'] = url_for(file_endpoint, folder=folder,
                                       path=base_path).replace(r'//', r'/')
        except:
            pass

    return hierarchy
